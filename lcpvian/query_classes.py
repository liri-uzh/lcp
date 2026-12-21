"""
query_classes.py: defines the Request and QueryInfo classes

This is where most of the logic or running a query from start to finish happens,
while the files query.py and tasks/query.py orchestrate the app-worker communication.
"""

import asyncio
import json
import logging
import os
import traceback

from aiohttp import web
from redis import Redis as RedisConnection
from arq.jobs import Job
from typing import cast, Any
from uuid import uuid4

from .abstract_query.create import json_to_sql
from .abstract_query.typed import QueryJSON

from .convert import _aggregate_results
from .jobfuncs import _db_query
from .redis_proxies import RedisDict, RedisList
from .typed import JSONObject, Batch, ResultsValue
from .utils import (
    _get_query_batches,
    _publish_msg,
    msg_id_for_pub,
    hasher,
    push_msg,
    CustomEncoder,
)
from .redis import get_redis, get_job_meta, set_job_meta
from .tasker import enqueue

QUERY_TTL = int(os.getenv("QUERY_TTL", 5000))
MAX_KWIC_LINES = int(os.getenv("DEFAULT_MAX_KWIC_LINES", 9999))
QUERY_TIMEOUT = int(os.getenv("QUERY_TIMEOUT", 1000))
UPLOAD_TIMEOUT = int(os.getenv("UPLOAD_TIMEOUT", 86400))


SERIALIZABLES = (
    int,
    float,
    bool,
    str,
    bytes,
    bytearray,
    list,
    tuple,
    set,
    frozenset,
    dict,
)


def _merge_results(exisitng: dict, incoming: dict):
    for k in incoming:
        if isinstance(exisitng.get(k), dict):
            exisitng[k].update(incoming[k])
        elif isinstance(exisitng.get(k), list):
            exisitng[k] += incoming[k]
        else:
            exisitng[k] = incoming[k]


class Request:
    """
    Received POST requests
    """

    def __init__(self, connection: RedisConnection, request: dict = {}):
        self._connection = connection
        request = cast(dict, request)
        id: str = str(request.get("id") or f"request::{uuid4()}")
        redis_request = RedisDict(connection, id)
        self._redis_request = redis_request

        if "hash" in redis_request:
            self.hash: str = cast(str, redis_request["hash"])
        self._full = cast(
            bool, request.get("full", False) or redis_request.get("full", False)
        )
        self._id = cast(str, id)

        if "id" in redis_request:
            return

        for k, v in request.items():
            redis_request[k] = v
        # The attributes below are immutable
        self.id: str = cast(str, redis_request["id"] or id)
        synchronous = redis_request.get("synchronous", False)
        self.synchronous: bool = cast(bool, synchronous)
        self.to_buffer: bool = cast(bool, redis_request.get("to_buffer") or synchronous)
        self.requested: int = cast(int, redis_request.get("requested", 0))
        self.full: bool = cast(bool, redis_request.get("full", False))
        self.raw_hits: bool = cast(bool, redis_request.get("raw_hits", False))
        self.offset: int = cast(int, redis_request.get("offset", 0))
        self.corpus: int = cast(int, redis_request.get("corpus", 1))
        self.user: str = cast(str, redis_request.get("user", ""))
        self.room: str = cast(str, redis_request.get("room", ""))
        languages: RedisList = cast(
            RedisList,
            redis_request.get("languages", RedisList(connection, f"{id}:languages")),
        )
        self.languages: RedisList = languages
        self.query: str = cast(str, redis_request.get("query", ""))
        self.to_export = cast(None | RedisDict, redis_request.get("to_export", None))
        if not isinstance(self.to_export, RedisDict):
            redis_request["to_export"] = {"format": "xml"} if self.to_export else {}
            self.to_export = redis_request["to_export"]
        # The attributes below are dynamic and need to update redis
        # job1: [200,400,30] --> sent lines 200 through 400, need 30 segments
        self.lines_batch: RedisDict = cast(
            RedisDict,
            redis_request.get(
                "lines_batch", RedisDict(connection, f"{id}:lines_batch")
            ),
        )
        # keep track of which hashes were already sent ({hash: 1, hash: 0})
        self.sent_hashes: RedisDict = cast(
            RedisDict,
            redis_request.get(
                "sent_hashes", RedisDict(connection, f"{id}:sent_hashes")
            ),
        )
        # {hash: {N: M}}
        self.segment_lines_for_hash: RedisDict = cast(
            RedisDict,
            redis_request.get(
                "segment_lines_for_hash",
                RedisDict(connection, f"{id}:segment_lines_for_hash"),
            ),
        )

    def __getattribute__(self, name: str):
        if name.startswith("_"):
            return super().__getattribute__(name)
        try:
            full = self._full
        except:
            full = False
        # manual re-implementation of @property decorator
        if name == "lines_sent_so_far":
            lines_batch = cast(dict, self.lines_batch)
            return sum(up for _, up, _ in lines_batch.values())
        elif full and name in ("requested", "offset"):
            return 0 if name == "offset" else MAX_KWIC_LINES
        try:
            # Try to retrieve the value from redis first
            assert name in self._redis_request, ReferenceError(
                f"Could not fint attribute {name} on request {self._id}"
            )
            value = self._redis_request[name]
        except:
            # Retrieve the internal value instead
            value = super().__getattribute__(name)
        return value

    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        if not name.startswith("_"):
            self._redis_request[name] = value

    def serialize(self) -> dict:
        """
        Return a dict that only contains key-value pairs in SERIALIZABLES.
        Use this to update the associated redis entry
        """
        obj: dict = {}
        for k in dir(self):
            if k.startswith("_"):
                continue
            attr = getattr(self, k)
            if not isinstance(attr, SERIALIZABLES):
                continue
            obj[k] = attr
        return obj

    def all_queries_done(self, qi: "QueryInfo") -> bool:
        """
        Check whether all the requests have gotten enough raw hits
        """
        so_far = int(self.lines_sent_so_far or 0)
        if not self.full and so_far >= self.requested:
            return True
        if qi.status != "complete":
            return False
        relevant_batches: list[str] = []
        nlines = 0
        for batch_hash, n in qi.query_batches.values():
            if nlines >= self.offset:
                relevant_batches.append(batch_hash)
            nlines += n
        return all(bh in self.sent_hashes for bh in relevant_batches)

    def is_done(self, qi: "QueryInfo") -> bool:
        """
        A request is done if the qi is complete (exhausted all batches)
        or if the number of lines sent reaches the requested amount
        """
        if not self.all_queries_done(qi):
            return False
        if not qi.kwic_keys or self.raw_hits:
            return True
        # Check whether the segment queries have completed and been sent
        all_segs_sent = True
        for batch_hash, (_, _, req_segs) in self.lines_batch.items():  # type: ignore
            batch_name = qi.get_batch_from_hash(batch_hash)
            batch_seg_hashes = qi.segments_for_batch.get(batch_name, {})
            batch_segs_sent = (
                sum(n for (sh, n) in self.sent_hashes.items() if sh in batch_seg_hashes)  # type: ignore
                >= req_segs
            )
            all_segs_sent = all_segs_sent and batch_segs_sent
        return all_segs_sent

    def delete_if_done(self, qi: "QueryInfo"):
        if not self.is_done(qi):
            return
        logging.debug(f"[{self.id}] DELETE REQUEST NOW")
        qi.delete_request(self)

    def lines_for_batch(self, qi: "QueryInfo", batch_name: str) -> tuple[int, int]:
        """
        Return the offset and number of lines required in the current job
        """
        if self.full:
            return next(
                ((0, int(n)) for b, n in qi.all_batches if b == batch_name), (0, 9999)
            )
        offset_and_lines_for_req = (0, 0)
        lines_before_job, lines_job = qi.get_lines_batch(batch_name)
        if self.offset > lines_before_job + lines_job:
            return offset_and_lines_for_req
        if self.offset + self.requested < lines_before_job:
            return offset_and_lines_for_req
        lines_for_req: int = self.requested
        offset_for_req: int = self.offset - lines_before_job
        if offset_for_req < 0:
            # we got lines before: we need fewer this time around
            lines_for_req += offset_for_req
            offset_for_req = 0
        if offset_for_req + lines_for_req > lines_job:
            lines_for_req = lines_job - offset_for_req
        offset_and_lines_for_req = (offset_for_req, lines_for_req)
        return offset_and_lines_for_req

    def get_payload(self, qi: "QueryInfo", batch_name: str = "") -> dict:
        ret: dict = {
            "job": qi.hash,
            "user": self.user,
            "room": self.room,
            "hash": self.hash,
            "batch_name": batch_name,
            "status": "satisfied" if self.is_done(qi) else "started",
        }
        if (
            ret["status"] == "satisfied"
            and qi.status == "complete"
            and self.all_queries_done(qi)
        ):
            ret["status"] = "finished"
        if not batch_name:
            batch_name = next(reversed(qi.done_batches))
        lines_before_batch, lines_this_batch = qi.get_lines_batch(batch_name)
        ret["total_results_so_far"] = lines_before_batch + lines_this_batch
        done_batches: list = []
        for name, n in qi.done_batches.items():
            done_batches.append([name, n])
            if name == batch_name:
                break
        done_words = sum(int(n) for (_, n) in done_batches)
        total_words = sum(int(n) for (_, n) in qi.all_batches) or 1
        ret["percentage_words_done"] = 100.0 * done_words / total_words
        len_done_batches = len(done_batches)
        len_all_batches = len(qi.all_batches)
        ret["batches_done"] = f"{len_done_batches}/{len_all_batches}"
        ret["percentage_done"] = 100.0 * len_done_batches / len_all_batches
        ret["projected_results"] = int(
            100 * (ret["total_results_so_far"] / (ret["percentage_words_done"] or 100))
        )
        batch_hash, _ = qi.query_batches.get(batch_name) or [None, None]
        if (
            batch_hash
            and len(qi.query_batches) > 1
            and all(bh == batch_hash for (bh, _) in qi.query_batches.values())
        ):
            # queries are not batch-dependent (same hash for each batch)
            ret["percentage_done"] = 100.0
            ret["percentage_words_done"] = 100.0
            ret["batches_done"] = len(qi.query_batches)
            ret["status"] = "finished"
        return ret

    def trim_result_for_fe(self, qi: "QueryInfo", payload: dict, batch_hash: str):
        """
        Limit the number of KWIC lines and segments when sending to frontend.
        Do not directly edit payload["result"] as it might be a RedisList object.
        """
        MAX_SENT_LINES = int(MAX_KWIC_LINES * 1.5)  # heuristics
        MAX_ANN_LINES = MAX_SENT_LINES
        # calculate the total number of sent segments already sent (outside from this batch)
        total_seg_sent = sum(
            cast(list, self.lines_batch.get(h, [0, 0, 0]))[2]
            for h in self.sent_hashes
            if h != batch_hash
        )
        kwic_keys = [str(k) for k in qi.kwic_keys]
        incoming_results = payload["result"]
        payload["result"] = {}
        results_keys = [k for k in incoming_results]
        for k in results_keys:
            if k == "-1":
                if total_seg_sent > MAX_SENT_LINES:
                    # Do not send any more segments if we're already past the max
                    payload["result"][k] = {}
                    continue
                payload["result"][k] = {
                    k: v
                    for n, (k, v) in enumerate(incoming_results[k].items())
                    if n < MAX_SENT_LINES
                }
            if k == "-2":
                if total_seg_sent > MAX_SENT_LINES:
                    # Do not send any more annotations if we're already past the max segments
                    payload["result"][k] = []
                    continue
                payload["result"][k] = [
                    v for n, v in enumerate(incoming_results[k]) if n < MAX_ANN_LINES
                ]
            if k not in kwic_keys:
                payload["result"][k] = incoming_results[k]
                continue
            payload["result"][k] = [
                v for n, v in enumerate(incoming_results[k]) if n < MAX_KWIC_LINES
            ]

    async def send_segments(
        self, app: web.Application, qi: "QueryInfo", batch_name: str
    ):
        """
        Fetch the segments lines for the batch, filter the ones needed for this request
        and send them to the client
        """
        if self.raw_hits:
            return
        logging.debug(f"[{self.id}] send segments {batch_name}")
        seg_hashes: list[str] = [x for x in qi.segments_for_batch[batch_name]]
        if all(x in self.sent_hashes for x in seg_hashes):
            return
        results: dict[str, Any] = {}
        for seg_hash in seg_hashes:
            if seg_hash in self.sent_hashes:
                continue
            seg_lines: dict[int, int] = self.segment_lines_for_hash[seg_hash].to_dict()  # type: ignore
            all_lines = qi.get_from_cache(seg_hash)
            seg_res: list = [
                line for nline, line in enumerate(all_lines) if str(nline) in seg_lines
            ]
            # prep_seg_lines = [line for rtype, *line in seg_res if rtype == -1]
            prep_seg_lines = {
                sid: line for rtype, (sid, *line) in seg_res if rtype == -1
            }
            meta_lines = [line for rtype, line in seg_res if rtype == -2]
            _merge_results(
                results,
                {
                    "-1": prep_seg_lines,
                    "-2": meta_lines,
                },
            )
            self.sent_hashes[seg_hash] = len(prep_seg_lines)
        results["0"] = {"result_sets": qi.result_sets, "meta_labels": qi.meta_labels}
        for k in results["0"]:
            if isinstance(results["0"][k], RedisList):
                results["0"][k] = results["0"][k].to_list()
            if isinstance(results["0"][k], RedisDict):
                results["0"][k] = results["0"][k].to_dict()
        nsegs = len(results["-1"])
        payload = self.get_payload(qi, batch_name)
        payload.update({"action": "segments", "result": results, "n_results": nsegs})
        if not self.is_done(qi):
            payload["more_data_available"] = True
        to_msg = (
            "to buffer"
            if self.to_buffer
            else f"to user '{self.user}' room '{self.room}'"
        )
        batch_hash, _ = qi.query_batches[batch_name]
        logging.debug(
            f"[{self.id}] Sending {nsegs} segments for batch {batch_name} (hash {qi.hash}; batch hash {batch_hash}) {to_msg}"
        )
        if self.to_export:
            xp_format = self.to_export.get("format", "xml") or "xml"
            req = next(r for r in qi.requests if r.to_export)
            exporter = app["exporters"][xp_format](req, qi)
            await exporter.export_payload(payload)
        elif self.to_buffer:
            req_buffer = app["query_buffers"][self.id]
            _merge_results(req_buffer, results)
        else:
            self.trim_result_for_fe(qi, payload, batch_hash)
            await push_msg(
                app["websockets"],
                self.room,
                payload,
                skip=None,
                just=(self.room, self.user),
            )
        logging.debug(f"[{self.id}] sent {nsegs} segments {batch_name}")

    async def send_query(self, app: web.Application, qi: "QueryInfo", batch_name: str):
        """
        Fetch the query results for the batch, filter the lines needed for this request
        and send them to the client
        """
        logging.debug(f"[{self.id}] send query {batch_name}")
        batch_hash, _ = qi.query_batches[batch_name]
        if batch_hash in self.sent_hashes:
            if len(qi.query_batches) > len(self.sent_hashes) and all(
                bh == batch_hash for (bh, _) in qi.query_batches.values()
            ):
                # running same query on each batch -> send confirmation message
                payload = self.get_payload(qi, batch_name)
                payload.update({"action": "query_result", "result": {}})
                await push_msg(
                    app["websockets"],
                    self.room,
                    cast(JSONObject, payload),
                    skip=None,
                    just=(self.room, self.user),
                )
            # If some lines were already sent for this job
            return
        batch_res: list = qi.get_from_cache(batch_hash)
        offset_this_batch, lines_this_batch = self.lines_for_batch(qi, batch_name)
        n_seg_ids: int = 0
        if lines_this_batch > 0 and qi.kwic_keys:
            n_seg_ids = len(
                qi.segment_ids_in_results(
                    batch_res,
                    offset_this_batch,
                    offset_this_batch + lines_this_batch,
                )
            )
        # The middle number is the number of lines sent
        self.lines_batch[batch_hash] = [offset_this_batch, lines_this_batch, n_seg_ids]
        _, results = await qi.get_stats_results()  # fetch any stats results first
        is_full = True if self.full else False
        lines_so_far = -1
        kwic_keys = [str(k) for k in qi.kwic_keys]
        for k, v in batch_res:
            sk = str(k)
            if sk not in kwic_keys:
                continue
            if sk not in results:
                results[sk] = []
            lines_so_far += 1
            if not is_full and lines_so_far < offset_this_batch:
                continue
            if not is_full and lines_so_far >= offset_this_batch + lines_this_batch:
                continue
            results[sk].append(v)
        self.sent_hashes[batch_hash] = len(results)
        results["0"] = {
            "result_sets": qi.result_sets,
            "meta_labels": qi.meta_labels,
        }
        for k in results["0"]:
            if isinstance(results["0"][k], RedisList):
                results["0"][k] = results["0"][k].to_list()
            if isinstance(results["0"][k], RedisDict):
                results["0"][k] = results["0"][k].to_dict()
        try:
            stats_key = qi.get_stats_key()
            _, stats_res = qi.get_from_cache(stats_key)
            results.update(stats_res)
        except:
            pass
        payload = self.get_payload(qi, batch_name)
        payload.update({"action": "query_result", "result": results})
        more_in_batch = (
            offset_this_batch + lines_this_batch < qi.get_lines_batch(batch_name)[1]
        )
        payload["more_data_available"] = more_in_batch
        to_msg = (
            "to buffer"
            if self.to_buffer
            else f"to user '{self.user}' room '{self.room}'"
        )
        actual_nlines = lines_so_far + 1 - offset_this_batch
        logging.debug(
            f"[{self.id}] Sending {actual_nlines} KWIC lines for batch {batch_name} ({batch_hash}; QI {qi.hash}) {to_msg}"
        )
        if self.to_export:
            xp_format = self.to_export.get("format", "xml") or "xml"
            req = next(r for r in qi.requests if r.to_export)
            exporter = app["exporters"][xp_format](req, qi)
            await exporter.export_payload(payload)
        elif self.to_buffer:
            req_buffer = app["query_buffers"][self.id]
            _merge_results(req_buffer, results)
        else:
            self.trim_result_for_fe(qi, payload, batch_hash)
            await push_msg(
                app["websockets"],
                self.room,
                cast(JSONObject, payload),
                skip=None,
                just=(self.room, self.user),
            )
        logging.debug(
            f"[{self.id}] sent {actual_nlines} KWIC lines for batch {batch_name}"
        )

    async def error(
        self, app: web.Application, qi: "QueryInfo", error: str = "unknown"
    ):
        logging.debug(f"[{self.id}] Error while running the query: {error}")
        if self.to_export:
            xp_format = self.to_export.get("format", "xml") or "xml"
            req = next(r for r in qi.requests if r.to_export)
            await app["exporters"][xp_format].error(
                error, qi.hash, offset=req.offset, requested=req.requested
            )
        if self.to_buffer:
            try:
                req_buffer = app["query_buffers"][self.id]
                req_buffer["error"] = error
            except:
                pass
        else:
            payload = {
                "status": "failed",
                "kind": "error",
                "value": f"Error while running the query: {error}",
            }
            await push_msg(
                app["websockets"],
                self.room,
                cast(JSONObject, payload),
                skip=None,
                just=(self.room, self.user),
            )
        qi.delete_request(self)

    async def respond(self, app: web.Application, payload: dict):
        """
        This method is called by the main app in sock.py
        after QI publishes a "callback_query" message with the batch name
        """
        typ: str = payload["callback_query"]
        qi: QueryInfo = QueryInfo(payload["hash"], connection=self._connection)
        batch_name: str = payload["batch"]
        if typ == "failure":
            await self.error(app, qi, payload.get("batch", "unknown"))
            return
        try:
            # handle redis sync issues (up to 2s to sync)
            async with asyncio.timeout(2):
                while batch_name not in qi.query_batches:
                    await asyncio.sleep(0.1)
            if typ == "main":
                await self.send_query(app, qi, batch_name)
            elif typ == "segments":
                await self.send_segments(app, qi, batch_name)
            # if not self.to_export:
            #     self.delete_if_done(qi)
            self.delete_if_done(qi)
        except Exception as e:
            tb = traceback.format_exc()
            await qi.publish("\n".join([str(e), tb]), "failure")


class QueryInfo:
    """
    Model the query based on the SQL of the first batch
    There is a single QueryInfo for potentially multiple POST requests (Request)
    """

    def __init__(
        self,
        qhash: str,
        connection: RedisConnection,
        json_query: dict | None = None,
        meta_json: dict | None = None,
        post_processes: dict | None = None,
        languages: list[str] | None = None,
        config: dict | None = None,
        local_queries: dict = {},
    ):
        self._connection = connection
        self.hash = qhash
        qi = self.qi
        self._json_query = qi.setdefault("json_query", json.dumps(json_query) or "")
        if config:
            config["batches"] = config.get("_batches", {})
        self.config = qi.setdefault(  # TODO: cleaner handling of super large doc_ids
            "config", {k: v for k, v in (config or {}).items() if k != "doc_ids"}
        )
        self.meta_json = qi.setdefault("meta_json", meta_json or {})
        self.post_processes = qi.setdefault("post_processes", post_processes or {})
        self.meta_labels = qi.setdefault("meta_labels", [])
        self.languages = qi.setdefault("languages", languages or [])
        self.local_queries = qi.setdefault("local_queries", local_queries or {})
        self.result_sets = cast(dict, self.meta_json).get("result_sets", [])
        if isinstance(self.result_sets, RedisList):
            self.result_sets = self.result_sets.to_list()

    async def enqueue(
        self,
        method: str,
        *args,
        job_id: str | None = None,
        **kwargs,
    ) -> Job | None:
        """
        Adds a job to the query or background queue, as appropriate
        Can be called either from the main app or from a worker
        """
        queue: str = (
            "background" if all(r.to_export for r in self.requests) else "query"
        )
        enqueued_job_ids = [jid for jid in self.enqueued_jobs]
        # Clear any job that needs to be cleared
        for jid in enqueued_job_ids:
            try:
                redis = await get_redis()
                job = Job(jid, redis=redis)
                job_status = await job.status()
                if job_status in ("complete", "not_found"):
                    self.enqueued_jobs.pop(jid, "")
            except:
                self.enqueued_jobs.pop(jid, "")
        # timeout = UPLOAD_TIMEOUT if queue == "background" else QUERY_TIMEOUT
        # timeout = 2  # 2s
        j = await enqueue(method, *args, **kwargs, job_id=job_id, queue=queue)
        j_meta = await get_job_meta(cast(Job, j))
        j_meta["qi_hash"] = self.hash  # used in failure callback
        await set_job_meta(cast(Job, j), j_meta)
        self.enqueued_jobs["" if j is None else j.job_id] = 1
        print("Enqueued jobs: ", [jid for jid in self.enqueued_jobs])
        return j

    def set_cache(self, key: str, data: Any):
        self._connection.set(key, json.dumps(data, cls=CustomEncoder))
        self._connection.expire(key, QUERY_TTL)

    def get_from_cache(self, key: str) -> list:
        res_json: str = cast(str, self._connection.get(key))
        self._connection.expire(key, QUERY_TTL)
        return cast(list, json.loads(res_json))

    async def query(
        self, qhash: str, script: str, params: dict = {}, ctx: dict = {}
    ) -> Any:
        """
        Helper to make sure the results are stored in redis
        """
        res = await _db_query(ctx, script, params=params)
        self.set_cache(qhash, res)
        return res

    async def publish(
        self, batch_name: str, typ: str, custom_payload: dict[str, Any] = {}
    ):
        """
        Notify the app that results are available
        """
        if typ == "failure":
            self.running_batches = {}
        msg_id: str = msg_id_for_pub()
        payload: dict[str, Any] = {
            "callback_query": typ,
            "batch": batch_name,
            "hash": self.hash,
        }
        for k, v in custom_payload.items():
            if v is None:
                payload.pop(k, None)
                continue
            payload[k] = v
        await _publish_msg(
            self._connection,
            payload,
            msg_id=msg_id,
        )

    def get_batch_from_hash(self, batch_hash: str) -> str:
        """
        Return the batch name correpsonding to a batch query hash
        """
        batch_name = next(
            (bn for bn, (bh, _) in self.query_batches.items() if bh == batch_hash), ""
        )
        return batch_name

    def segment_ids_in_results(
        self,
        results: list,
        offset: int = 0,
        upper: int | None = None,
    ) -> dict[str, int | list[int]]:
        """
        Return the unique segment IDs listed in the results for the provided offset+upper.
        If the hits include a char_range for the context, it will be the value, else 1
        """
        config = self.config
        if isinstance(config, RedisDict):
            config = config.to_dict()
        kwic_keys: list[str] = self.kwic_keys
        result_sets = self.result_sets
        char_ranges: list[int | None] = [
            next(
                (
                    n
                    for n, y in enumerate(x.get("attributes", []))
                    if y.get("name") == "char_ranges"
                ),
                None,
            )
            for x in result_sets
        ]
        contexts = [
            next(
                (y for y in x.get("attributes", []) if y.get("name") == "identifier"),
                None,
            )
            for x in result_sets
        ]
        counter = -1
        segment_ids: dict[str, int | list[int]] = {}
        for key, hit in results:
            sid, *_ = hit
            if str(key) not in kwic_keys:
                continue
            counter += 1
            if counter < offset:
                continue
            if upper is not None and counter >= upper:
                break
            v: int | list[int] = 1
            if char_ranges[key - 1]:
                v = cast(list[int], hit[char_ranges[key - 1]])
                ctx = contexts[key - 1]
                if ctx and ctx.get("layer") == config["firstClass"]["segment"]:
                    v = [v[0] - 2, v[1] + 2]
            segment_ids[str(sid)] = v
        return segment_ids

    # Getters and setters to keep in sync with redis
    @property
    def enqueued_jobs(self) -> dict[str, int]:
        if "enqueued_jobs" not in self.qi:
            self.qi["enqueued_jobs"] = {}
        return cast(dict[str, int], self.qi["enqueued_jobs"])

    @enqueued_jobs.setter
    def enqueued_jobs(self, value: dict[str, int]):
        self.qi["enqueued_jobs"] = value

    @property
    def json_query(self) -> dict:
        return json.loads(self._json_query)

    @property
    def running_batches(self) -> dict[str, int]:
        if "running_batches" not in self.qi:
            self.qi["running_batches"] = {}
        running_batches = cast(dict[str, int], self.qi["running_batches"])
        return running_batches

    @running_batches.setter
    def running_batches(self, value: dict[str, int]):
        if "running_batches" not in self.qi:
            self.qi["running_batches"] = {}
        old_keys = list(self.qi["running_batches"].keys())
        for k in old_keys:
            if k in value:
                continue
            del self.qi["running_batches"][k]
        for k, v in value.items():
            self.qi["running_batches"][k] = v

    @property
    def done_batches(self) -> dict[str, int]:
        if "done_batches" not in self.qi:
            self.qi["done_batches"] = {}
        done_batches = cast(dict[str, int], self.qi["done_batches"])
        return done_batches

    @done_batches.setter
    def done_batches(self, value: dict[str, int]):
        if "done_batches" not in self.qi:
            self.qi["done_batches"] = {}
        for k, v in value.items():
            self.qi["done_batches"][k] = v

    @property
    def query_batches(self) -> dict:
        """
        Map batch names with (batch_hash, n_kwic_lines)
        """
        if "query_batches" not in self.qi:
            self.qi["query_batches"] = {}
        return cast(dict, self.qi["query_batches"])

    @query_batches.setter
    def query_batches(self, value: dict):
        if "query_batches" not in self.qi:
            self.qi["query_batches"] = {}
        for k, v in value.items():
            self.qi["query_batches"][k] = v

    @property
    def segments_for_batch(self) -> dict[str, dict[str, dict[str, int]]]:
        """
        batch_hash->{segment_hash->segment_ids, segment_hash->segment_ids}
        """
        if "segments_for_batch" not in self.qi:
            self.qi["segments_for_batch"] = {}
        return cast(dict[str, dict[str, dict[str, int]]], self.qi["segments_for_batch"])

    @segments_for_batch.setter
    def segments_for_batch(self, value: dict):
        if "segments_for_batch" not in self.qi:
            self.qi["segments_for_batch"] = {}
        for k, v in value.items():
            self.qi["segments_for_batch"][k] = v

    def has_request(self, request: Request):
        return any(r.id == request.id for r in self.requests)

    def add_request(self, request: Request):
        request.hash = self.hash
        if "requests" not in self.qi:
            self.qi["requests"] = []
        if request.id in self.qi["requests"]:
            return
        self.qi["requests"].append(request.id)

    def delete_request(self, request: Request):
        idx = next(
            (n for n, rid in enumerate(self.qi["requests"]) if rid == request.id), -1
        )
        if idx < 0:
            return
        self.qi["requests"].pop(idx)

    async def stop_request(self, request: Request):
        """
        Stop an active request and cancels any related active query as applicable
        """
        self.delete_request(request)
        if self.requests:
            logging.debug("other requests still pending, not cancelling the jobs")
            return
        jids = [jid for jid in self.enqueued_jobs]
        logging.debug(f"Stopping all jobs for request {request.id} (JIDs: {jids})")
        for jid in jids:
            try:
                redis = await get_redis()
                job = Job(jid, redis=redis)
                await job.abort()
                self.enqueued_jobs.pop(jid, "")
            except:
                pass
        self.enqueued_jobs = self.enqueued_jobs
        logging.debug(
            f"Stopped all jobs for request {request.id} (remaining JIDs: {[jid for jid in self.enqueued_jobs]})"
        )

    def get_lines_batch(self, batch_name: str) -> tuple[int, int]:
        """
        Return the number of kwic lines in the batches before this one
        and the number of kwic lines in this batch
        """
        lines_before_batch: int = 0
        lines_this_batch: int = 0
        for bn, (_, nlines) in self.query_batches.items():
            if bn == batch_name:
                lines_this_batch = nlines
                break
            lines_before_batch += nlines
        return (lines_before_batch, lines_this_batch)

    async def get_stats_results(self) -> tuple[list, dict]:
        """
        All the non-KWIC results
        """
        if not self.query_batches:
            return ([], {})
        try:
            redis = await get_redis()
            first_job = next(
                Job(qjid, redis=redis) for qjid, _ in self.query_batches.values()
            )
            first_job_meta = await get_job_meta(first_job)
            batches, stats = first_job_meta.get("stats_results", ([], {}))
            return (batches, stats)
        except:
            return ([], {})

    def decide_next_batch(self, previous_batch: str | None = None) -> list:
        """
        Return the batches in an optimized ordered.

        Pick the smallest batch first. Query the smallest available result until
        `requested` results are collected. Then, using the result count of the
        queried batches and the word counts of the remaining batches, predict the
        smallest next batch that's likely to yield enough results and return it.

        If no batch is predicted to have enough results, pick the smallest
        available (so more results go to the frontend faster).
        """
        # Sort the done batches by the order in which they were sent:
        # get_lines_batch(batch) return (previous_lines,batch_lines)
        sorted_done_batches = sorted(
            [b for b in self.done_batches], key=lambda b: self.get_lines_batch(b)[0]
        )

        # First batch of the request
        if not previous_batch:
            # If no batches done at all: just use the first one
            if not sorted_done_batches:
                sorted_all_batches = sorted(self.all_batches, key=lambda b: b[1])
                # always choose rest first if least amount of tokens
                restbatch = next(
                    (b for b in sorted_all_batches if cast(str, b[0]).endswith("rest")),
                    None,
                )
                if restbatch and restbatch[1] == sorted_all_batches[0][1]:
                    return restbatch
                # return smallest batch
                return sorted_all_batches[0]
            first_done_batch = sorted_done_batches[0]
            # If some batches are done, make sure to use the first one
            return next(b for b in self.all_batches if b[0] == first_done_batch)

        # return the batch after 'previous' in done_batches if it's in there
        list_done_batches = [[b, n] for b, n in self.done_batches.items()]
        next_batch: list = next(
            (
                b
                for n, b in enumerate(list_done_batches)
                if n > 0 and list_done_batches[n - 1][0] == previous_batch
            ),
            [],
        )
        if next_batch:
            return next_batch

        buffer = 0.1  # set to zero for picking smaller batches
        while len(self.done_batches) < len(self.all_batches):
            so_far = self.total_results_so_far
            # set here ensures we don't double count, even though it should not happen
            total_words_processed_so_far = (
                sum([int(x) for x in self.done_batches.values()]) or 1
            )
            proportion_that_matches = so_far / total_words_processed_so_far
            first_not_done: list[str | int] | None = None
            for batch in self.all_batches:
                batch_name = batch[0]
                if batch_name in self.done_batches:
                    continue
                if self.full:
                    return batch
                if not first_not_done:
                    first_not_done = batch
                expected = cast(int, batch[-1]) * proportion_that_matches
                if float(expected) >= float(self.required + (self.required * buffer)):
                    return batch
            return cast(list, first_not_done)

        return []

    # Pseudo-attributes (no need to keep in sync)
    @property
    def qi(self) -> dict:
        qi = cast(dict, RedisDict(self._connection, f"query_info::{self.hash}"))
        return qi

    @property
    def requests(self) -> list[Request]:
        """
        Return the associated requests
        The class Request already implements utmost recency
        """
        reqs: list[Request] = []
        requests = self.qi["requests"] or []
        for rid in requests:
            try:
                reqs.append(Request(self._connection, {"id": rid}))
            except:
                # Do no create a Request object if the ID isn't in redis
                pass
        return reqs

    @property
    def all_batches(self) -> list[list[str | int]]:
        return _get_query_batches(self.config, self.languages)

    @property
    def kwic_keys(self) -> list[str]:
        return [
            str(n)
            for n, mr in enumerate(self.result_sets, start=1)
            if mr.get("type") == "plain"
        ]

    @property
    def stats_keys(self) -> list[str]:
        return [
            str(n)
            for n, mr in enumerate(self.result_sets, start=1)
            if mr.get("type") != "plain"
        ]

    @property
    def status(self) -> str:
        if len(self.done_batches) >= len(self.all_batches):
            return "complete"
        if self.total_results_so_far >= self.required:
            return "satisfied"
        return "started"

    @property
    def full(self) -> bool:
        return any(r.full for r in self.requests) if self.requests else False

    @property
    def required(self) -> int:
        """
        The required number of results lines is the max offset+requested out of all the Request's
        """
        return (
            max(r.offset + r.requested for r in self.requests) if self.requests else 0
        )

    @property
    def total_results_so_far(self) -> int:
        return sum(nlines for _, nlines in self.query_batches.values())

    def get_stats_key(self) -> str:
        json_results = list(self.json_query["results"])
        filters_str = json.dumps([[
            r["resultsAnalysis"].get("filter", []) for r in json_results
            if "resultsAnalysis" in r
        ]])
        stats_hash = hasher(self.hash + filters_str)
        return f"{stats_hash}::stats"

    def sort_analysis(
        self, meta_json: dict, key: int, rows: ResultsValue
    ) -> ResultsValue:
        meta = cast(dict, meta_json["result_sets"][key - 1])
        if meta.get("type") != "analysis":
            return rows
        attributes = meta.get("attributes", [])
        idx_first_aggretate = next(
            (n for n, a in enumerate(attributes) if a.get("type") == "aggregate"), -1
        )
        if idx_first_aggretate < 0:
            return rows
        return cast(
            ResultsValue,
            sorted(
                rows, key=lambda r: cast(list, r)[idx_first_aggretate + 1], reverse=True
            ),
        )

    async def run_aggregate(
        self,
        offset: int,
        batch: list,
    ):
        """
        Aggregate the stats results, or fetch from cache
        """
        if not self.stats_keys:
            return
        batch_name: str = batch[0]
        stats_key = self.get_stats_key()
        try:
            stats_batches, stats_results = self.get_from_cache(stats_key)
            if batch_name in stats_batches:
                # No need to run aggregate: cache already has this batch
                return
        except:
            stats_batches, stats_results = [], {}
        new_stats_batches = [b for b in stats_batches] + [batch_name]
        # No need to constantly access meta_json and post_processes as RedisDict's
        meta_json: dict = (
            self.meta_json.to_dict()
            if isinstance(self.meta_json, RedisDict)
            else self.meta_json
        )
        post_processes: dict = (
            self.post_processes.to_dict()
            if isinstance(self.post_processes, RedisDict)
            else self.post_processes
        )
        batch_hash, _ = self.query_batches[batch_name]
        res: list = self.get_from_cache(batch_hash)
        done_batches = cast(
            list[Batch],
            [
                (1, self.config.get("schema_path", ""), b, n)  # dummy corpus id
                for b, n in self.done_batches.items()
            ],
        )
        _, to_send, _, _, _ = await _aggregate_results(
            res,
            stats_results,
            meta_json,
            post_processes,
            batch,
            done_batches,
        )
        new_stats_results = {
            k: self.sort_analysis(meta_json, k, v)
            for k, v in to_send.items()
            if str(k) in self.stats_keys
        }
        self.set_cache(stats_key, [new_stats_batches, new_stats_results])
        return

    async def run_query_on_batch(self, batch, ctx: dict = {}) -> str:
        """
        Send and run a SQL query againt the DB
        then update the QueryInfo and Request's accordingly
        and launch any required sentence/meta queries
        """
        batch_name, batch_n = batch
        config = self.config
        if isinstance(config, RedisDict):
            config = config.to_dict()
        json_query = self.json_query
        if isinstance(json_query, RedisDict):
            json_query = json_query.to_dict()
        sql_query, _, _ = json_to_sql(
            cast(QueryJSON, json_query),
            schema=config.get("schema_path", ""),
            batch=batch_name,
            config=config,
            lang=self.languages[0] if self.languages else None,
        )
        batch_hash = hasher(sql_query)
        res = await self.query(batch_hash, sql_query, ctx=ctx)
        res = res if res else []
        # n_res can be None if there were no matches -> use 0 instead
        n_res = next(r[0] for n, r in res if str(n) == "0") or 0
        self.query_batches[batch_name] = (batch_hash, n_res)
        if batch_name not in self.done_batches:
            self.done_batches[batch_name] = batch_n
        return batch_hash
