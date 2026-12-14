"""
utils.py: all miscellaneous helpers and tools used by backend
"""

import asyncio
import importlib.util
import json
import logging
import numpy as np
import os
import re
import shutil
import traceback
import uuid

from arq.worker import logger as arq_logger
from dotenv import load_dotenv
from asyncpg import Connection, Range, Box
from collections import Counter
from collections.abc import Awaitable, Callable, Coroutine
from datetime import date, datetime
from hashlib import md5
from io import BytesIO
from redis import Redis
from typing import Any, cast, TypeAlias
from uuid import uuid4

from aiohttp import web

from arq import ArqRedis
from redis.asyncio import Redis as AsyncRedis
from redis._parsers import _AsyncHiredisParser, _AsyncRESP3Parser  # type: ignore
from redis.utils import HIREDIS_AVAILABLE

DefaultParser: Any

if HIREDIS_AVAILABLE:
    DefaultParser = _AsyncHiredisParser
else:
    DefaultParser = _AsyncRESP3Parser

ParserClass = DefaultParser

from rq.command import PUBSUB_CHANNEL_TEMPLATE

from arq.jobs import Job, JobDef

from .authenticate import Authentication

from .redis import get_shared_redis
from .typed import (
    Config,
    CorpusConfig,
    CorpusTemplate,
    JSON,
    JSONObject,
    MainCorpus,
    ObservableDict,
    ObservableList,
    _serialize_observable,
    SentJob,
    Websockets,
)
from .abstract_query.utils import SQLCorpus, sql_str, literal_sql

CSV_DELIMITERS = [",", "\t"]
CSV_QUOTES = ['"', "\b"]

PUBSUB_CHANNEL = PUBSUB_CHANNEL_TEMPLATE % "lcpvian"

TRUES = {"true", "1", "y", "yes"}
FALSES = {"", "0", "null", "none"}

MESSAGE_TTL = 5000  # re-defined from .env in load_env

MEDIA_EXTENSIONS = ("mp3", "mp4", "wav", "ogg", "png", "jpg", "jpeg", "bmp")

# The query in get_config is complex because we inject the possible values of the global attributes in corpus_template
CONFIG_SELECT = """
mc.corpus_id,
mc.name,
mc.current_version,
mc.version_history,
mc.description,
mc.corpus_template::jsonb || a.glob_attr::jsonb AS corpus_template,
mc.schema_path,
mc.token_counts,
mc.mapping,
mc.enabled,
mc.sample_query,
mc.project_id::text
"""
CONFIG_JOIN = """CROSS JOIN
(SELECT
    json_build_object('glob_attr', jsonb_object_agg(
        t4.typ,
        case
            when array_length(t4.labels,1)=1 then to_json(t4.labels[1])
            else to_json(t4.labels)
        end
    )) AS glob_attr
    FROM
        (SELECT
            pg_type.typname AS typ,
            array_agg(pg_enum.enumlabel) AS labels
            FROM pg_enum
            JOIN pg_type ON pg_type.oid = pg_enum.enumtypid
            JOIN
                (SELECT
                    DISTINCT t2each.key AS typname
                    FROM
                        (SELECT
                            t1each.key AS layer,
                            t1each.value->>'attributes' AS attributes
                            FROM
                                (SELECT corpus_template->>'layer' AS lay FROM main.corpus) t1,
                                json_each(t1.lay::json) t1each
                        ) t2,
                        json_each(t2.attributes::json) t2each
                    WHERE
                        t2each.value->>'isGlobal' = 'true'
                ) t3 ON t3.typname = pg_type.typname
            GROUP BY typ
        ) t4
) a
"""

LR = "{}"


def _load_top_module_file(name: str, path: str):
    mod_spec = importlib.util.spec_from_file_location(
        name,
        os.path.join(os.path.split(os.path.dirname(__file__))[0], path),
    )
    assert mod_spec, RuntimeError(f"Could not find {name} at {path}")
    assert mod_spec.loader, RuntimeError(f"Could not find a loader for {name}")
    mod = importlib.util.module_from_spec(mod_spec)
    mod_spec.loader.exec_module(mod)
    return mod


class LCPApplication(web.Application):

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._keys: dict[str, web.AppKey] = {}
        return None

    def addkey(self, name: str, kind: Any, value: Any) -> None:
        key: web.AppKey = web.AppKey(name, kind)
        self[key] = value
        self._keys[name] = key
        return None

    def __getitem__(self, a: str | web.AppKey) -> Any:
        if a in self._keys:
            assert isinstance(a, str)
            return self[self._keys[a]]
        return super().__getitem__(a)


class Interrupted(Exception):
    """
    Used when a user interrupts a query from frontend
    """

    pass


class CustomEncoder(json.JSONEncoder):
    """
    Fix numpy objects and dates, otherwise normal serialisation
    Also handle ranges from postgres
    """

    def default(self, obj: Any) -> JSON:
        if isinstance(obj, bytes):
            return obj.decode("utf-8")
        if isinstance(obj, np.integer):
            return int(obj)
        if isinstance(obj, np.floating):
            return float(obj)
        if isinstance(obj, uuid.UUID):
            return str(obj)
        if isinstance(obj, (datetime, date)):
            return obj.isoformat()
        if isinstance(obj, Range):
            return [obj.lower, obj.upper]
        if isinstance(obj, Box):
            return [obj.low.x, obj.low.y, obj.high.x, obj.high.y]
        if isinstance(obj, (ObservableDict, ObservableList)):
            return obj._serialize()
        if isinstance(obj, (tuple, list)):
            return [_serialize_observable(x) for x in obj]
        if isinstance(obj, dict):
            return {k: _serialize_observable(v) for k, v in obj.items()}
        try:
            default: JSON = json.JSONEncoder.default(self, obj)
        except:
            default = obj
        return default


class Timer:
    def __init__(self, duration):
        self._start = datetime.now()
        self._duration = duration

    def elapsed(self):
        diff = datetime.now() - self._start
        return diff.total_seconds() > self._duration


def load_env() -> None:
    """
    Load .env from ~/lcp/.env if present, otherwise from current dir/dotenv defaults
    """
    # re-define MESSAGE_TTL here
    global MESSAGE_TTL
    ENVFILE = ".env.docker" if os.getenv("IS_DOCKER") else ".env"
    current = os.path.join(os.getcwd(), ".env")
    installed_path = os.path.expanduser("~/lcp/.env")
    loaded = False
    if os.path.isfile(installed_path):
        try:
            load_dotenv(installed_path, override=True)
            print(f"Loaded .env from {installed_path}")
            MESSAGE_TTL = int(os.getenv("REDIS_WS_MESSSAGE_TTL", 5000))
            return None
        except:
            print(f"Could not load {installed_path}...")
    if not loaded:
        load_dotenv(ENVFILE, override=True)
        MESSAGE_TTL = int(os.getenv("REDIS_WS_MESSSAGE_TTL", 5000))
        print(f"Loaded .env from {current}")
    return None


def setup() -> None:
    """
    Command user can run as `lcp-setup` -- right now it just makes a .env

    We could add argparsing, input() based formatting of the .env, etc etc.
    """
    home = os.path.expanduser("~/lcp")
    os.makedirs(home, exist_ok=True)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env_ex = os.path.join(root, ".env.example")
    out = os.path.join(home, ".env")
    if not os.path.isfile(out):
        shutil.copyfile(env_ex, out)
        print(f"""
            Created: {out} ...
            Edit this file with needed values for the app to run,
            then run `lcp` and `lcp-worker` commands to start app
            """.strip())


def _sanitize_header(header_key_or_value: str) -> str:
    return header_key_or_value.strip().replace("\n", "").replace("\r", "")


def sanitize_filename(filename: str) -> str:
    return re.sub(r"^[ .]|[/<>:\"\\|?*]+|[ .]$", "_", filename)


def sanitize_xml_attribute_name(name: str) -> str:
    # Replace invalid characters with an underscore
    # Invalid characters include anything that is not a valid XML character
    name = re.sub(r"[^a-zA-Z0-9_.-]", "_", name)

    # Ensure name starts with a letter or underscore
    if name and not name[0].isalpha() and name[0] != "_":
        name = "_" + name  # Prepend an underscore if it starts with a digit

    # Additional rule: XML names cannot be a vs reserved name ('xml' in any case)
    if name.lower() == "xml":
        name = "xml_attr"  # Change if it conflicts with reserved name

    return name


def ensure_authorised(func: Callable[..., Any]) -> Callable[..., Any]:
    """
    auth decorator, still wip
    """
    return func


def _check_email(email: str) -> bool:
    """
    Is an email address valid?
    """
    regex = r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b"
    return bool(re.fullmatch(regex, email))


async def _general_error_handler(
    kind: str, exc: Exception, request: web.Request
) -> None:
    """
    Catch exception, log it, try to send ws message
    """
    try:
        request_data = await request.json()
    except json.decoder.JSONDecodeError:
        return None
    tb = ""
    if hasattr(exc, "__traceback__"):
        tb = "".join(traceback.format_tb(exc.__traceback__))
    user = cast(str, request_data.get("user", ""))
    room = cast(str | None, request_data.get("room", None))
    # TODO(ARQ_MIGRATION): Update job ID extraction for Arq
    job = str(exc).split("arq:job:")[-1] if kind == "timeout" else ""
    jso = {
        "user": user,
        "room": room,
        "error": str(exc),
        "status": kind,
        "action": kind,
        "traceback": tb,
    }
    msg = f"Warning: {kind}"
    if job:
        msg += f" -- {job}"
        jso["job"] = job
    logging.warning(msg, extra=jso)
    if user:
        connection = request.app["redis"]
        connection.publish(PUBSUB_CHANNEL, json.dumps(jso, cls=CustomEncoder))
    return None


async def handle_timeout(exc: Exception, request: web.Request) -> None:
    """
    If a job dies due to TTL, we send this...
    """
    await _general_error_handler("timeout", exc, request)


async def handle_bad_request(exc: Exception, request: web.Request) -> None:
    """
    If BE raises an HTTPBadRequest error
    """
    await _general_error_handler(str(exc), exc, request)


async def _get_redis_obj(
    connection: Redis | AsyncRedis | ArqRedis, key: str
) -> dict[str, Any]:
    obj_str = "{}"
    if isinstance(connection, Redis):
        obj_str = connection.get(key) or "{}"
    else:
        payload = await connection.get(key)
        obj_str = cast(str, payload) or "{}"
    obj = json.loads(obj_str)
    return obj


async def _update_redis_obj(
    connection: Redis | AsyncRedis | ArqRedis,
    key: str,
    info: dict[str, Any] = {},
) -> dict[str, Any]:
    obj_str = "{}"
    if isinstance(connection, Redis):
        obj_str = connection.get(key) or "{}"
    else:
        payload = await connection.get(key)
        obj_str = cast(str, payload) or "{}"
    obj = json.loads(obj_str)
    for k, v in info.items():
        obj[k] = v
    if isinstance(connection, Redis):
        connection.set(key, json.dumps(obj, cls=CustomEncoder))
        connection.expire(key, MESSAGE_TTL)
    else:
        await connection.set(key, json.dumps(obj, cls=CustomEncoder))
        await connection.expire(key, MESSAGE_TTL)
    return obj


async def _get_query_info(
    connection: Redis | AsyncRedis | ArqRedis,
    hash: str = "",
) -> dict[str, Any]:
    qi_key = f"query_info::{hash}"
    qi = await _get_redis_obj(connection, qi_key)
    return qi


async def sem_coro(
    semaphore: asyncio.Semaphore, coro: Awaitable[list[tuple[int | str | bool]]]
) -> list[tuple[int | str | bool]]:
    """
    Stop too many tasks from running at once
    """
    async with semaphore:
        return await coro


async def gather(
    n: int, tasks: list[Coroutine[None, None, Any]], name: str | None = None
) -> list[list[tuple[int | str | bool]]]:
    """
    A replacement for asyncio.gather that runs a maximum of n tasks at once.
    If any task errors, we cancel all tasks in the group that share the same name

    Used exclusively during upload/import right now

    Like asyncio.gather, it returns a list containing the results from the
    coroutine `tasks`,

    If there is an error, we try to cancel all jobs of the same type (name)
    """
    if n > 0:
        semaphore = asyncio.Semaphore(n)
        tsks = [asyncio.create_task(sem_coro(semaphore, c), name=name) for c in tasks]
    else:
        tsks = [asyncio.create_task(c, name=name) for c in tasks]
    try:
        gathered: list[list[tuple[int | str | bool]]] = await asyncio.gather(*tsks)
        return gathered
    except BaseException as err:
        print(f"Error while gathering tasks: {str(err)[:1000]}. Cancelling others...")
        running_tasks = asyncio.all_tasks()
        # Commenting this out for now, otherwise importer.cleanup won't run from the exception catcher
        # current = asyncio.current_task()
        # if current is not None:
        #     try:
        #         current.cancel()
        #     except Exception:
        #         pass
        #     name = current.get_name()
        #     running_tasks.remove(current)
        for task in running_tasks:
            if name is not None and task.get_name() == name:
                task.cancel()
        raise err


async def push_msg(
    sockets: Websockets,
    session_id: str,
    msg: JSONObject | bytes,
    skip: tuple[str | None, str] | None = None,
    just: tuple[str | None, str] | None = None,
) -> None:
    """
    Send JSON websocket message to one or more users/rooms

    A message can be sent to all users by passing an empty string as session_id
    """
    sent_to: set[tuple[str | None, str]] = set()
    # for room, users in sockets.items():
    for room in list(sockets):  # prevent size change during iteration
        if room not in sockets:  # in case sockets changed during iteration
            continue
        users = sockets[room]
        if session_id and room != session_id:
            continue
        for conn, user_id in users:
            if (room, user_id) in sent_to:
                continue
            if skip and (room, user_id) == skip:
                continue
            if just and (room, user_id) != just:
                continue
            try:
                if isinstance(msg, bytes):
                    await conn.send_bytes(msg)
                else:
                    await conn.send_json(msg)
            except ConnectionResetError:
                print(f"Connection reset: {room}/{user_id}")
                pass
            sent_to.add((room, user_id))


def _format_config_query(template: str) -> str:
    """
    Select the appropriate fields from main.corpus
    and inject the possible values of the global attributes in corpus_template
    """
    return template.format(selects=CONFIG_SELECT, join=CONFIG_JOIN)


async def _set_config(payload: JSONObject, app: web.Application) -> None:
    """
    Helper to set the configuration on the app
    """
    # assert needed for mypy
    assert isinstance(payload["config"], dict)
    n_enabled = len(
        [x for x in payload["config"].values() if cast(dict, x).get("enabled")]
    )
    print(f"Config loaded: {n_enabled} / {len(payload['config'])} corpora")
    cast(LCPApplication, app).addkey("config", Config, payload["config"])
    payload["action"] = "update_config"
    await push_msg(app["websockets"], "", payload)
    app["redis"].set("app_config", json.dumps(payload["config"]))
    app["redis"].expire("app_config", MESSAGE_TTL)

    return None


def filter_already_running(record):
    """
    Arq logs (normal-activity) "job already running elsewhere" at DEBUG level
    There can be a whole lot of those, so filter them out
    """
    msg = record.getMessage()
    out = msg.endswith("already running elsewhere")
    # Also, only print GET requests to /search/ every 10s to prevent flooding
    out = (
        out
        or re.search(r"GET /api/corpora/.+/search/.+/request::", msg) is not None
        and datetime.now().second % 10 > 0
    )
    return not out


def configure_logging():
    """
    Set level and format of log messages. Call when starting the main app or a worker
    """
    logging.basicConfig(
        format="%(asctime)s %(message)s",
        datefmt="%m/%d/%Y %I:%M:%S %p",
        level=logging.DEBUG,
    )
    logging.getLogger("aiohttp.access").addFilter(filter_already_running)
    arq_logger.addFilter(filter_already_running)


def _structure_descriptions(descs: dict) -> dict:
    ret: dict = {}
    for k, v in descs.items():
        ret[k] = {}
        if "attributes" in v and isinstance(v["attributes"], dict):
            if attrs := _structure_descriptions(v["attributes"]):
                ret[k]["attributes"] = attrs
        if "keys" in v and isinstance(v["keys"], dict):
            if ks := _structure_descriptions(v["keys"]):
                ret[k]["keys"] = ks
        if "description" in v and isinstance(v["description"], str):
            if not ret[k]:
                ret[k] = v["description"]
            else:
                ret[k]["description"] = v["description"]
        if not ret[k]:
            ret.pop(k)
    return ret


subtype: TypeAlias = list[dict[str, str]]


def _filter_corpora(
    authenticator: Authentication,
    config: Config,
    app_type: str,
    user_data: JSONObject | None,
    get_all: bool = False,
) -> Config:
    """
    Filter corpora based on app type and user projects
    """
    corpora: dict[str, CorpusConfig] = {
        idx: corpus
        for idx, corpus in config.items()
        if authenticator.check_corpus_allowed(idx, user_data, app_type, get_all)
    }
    return corpora


def _remove_sensitive_fields_from_corpora(corpora: dict) -> dict:
    """
    Remove or obfuscate sensitive fields from corpora configuration, such as SWISSUbase tokens.
    """
    filtered = {}
    for name, config in corpora.items():
        config_copy = config.copy()
        swissubase = config_copy.get("meta", {}).get("swissubase", {})

        token = swissubase.get("apiAccessToken")
        if token:
            swissubase["apiAccessToken"] = f"{token[:3]}...{token[-3:]}"

        filtered[name] = config_copy
    return filtered


def _row_to_value(
    tup: MainCorpus,
    project: str | None = None,
) -> CorpusConfig:
    """
    Take a row of the main.corpus table and make a CorpusConfig dict
    """
    (
        corpus_id,
        name,
        current_version,
        version_history,
        description,
        template,
        schema_path,
        token_counts,
        mapping,
        enabled,
        sample_query,
        project_id,
    ) = tup
    ver = str(current_version)
    corpus_template = cast(CorpusTemplate, template)
    if not enabled:
        print(f"Corpus disabled: {name}={corpus_id}")

    schema_path = schema_path.replace("<version>", ver)
    if not schema_path.endswith(ver):
        schema_path = f"{schema_path}{ver}"
    layer = corpus_template.get("layer", {})
    fc = corpus_template.get("firstClass", {})
    tok = fc.get("token", "")
    cols = [str(k) for k in layer.get(tok, {}).get("attributes", {}).keys()]

    projects: list[str] = corpus_template.get("projects", [])
    if not projects:
        projects = ["all"]
    if project and project not in projects:
        projects.append(project)
    corpus_template["projects"] = projects

    rest = {
        "shortname": name,
        "corpus_id": int(corpus_id),
        "current_version": int(ver) if ver.isnumeric() else ver,
        "version_history": version_history,
        "description": description,
        "schema_path": schema_path,
        "token_counts": token_counts,
        "mapping": mapping,
        "enabled": enabled,
        "segment": fc.get("segment"),
        "token": fc.get("token"),
        "document": fc.get("document"),
        "column_names": cols,
        "sample_query": sample_query,
        "project_id": project_id,
    }

    together = {**corpus_template, **rest}
    return cast(CorpusConfig, together)


async def _get_sent_ids(
    conn: ArqRedis, associated: str | list[str], total: int, offset: int = 0
) -> list[int] | list[str]:
    """
    Helper to format the query to retrieve sentences: get a list of unique sent
    ids needed in order to create KWIC results
    """
    seg_ids: set[str | int] = set()
    out: list[int] = []
    job = _get_associated_query_job(associated, conn)
    job_result = await job.result_info()
    if job.status in ("stopped", "canceled"):
        raise Interrupted()
    if job_result is None or job_result.result is None:
        return out
    job_info = await job.info()
    # query jobs are set by do_batch, which always takes the query hash as first argument
    qhash = cast(JobDef, job_info).args[0]
    prev_results = job_result.result
    query_info = await _get_query_info(conn, hash=qhash)
    rs = query_info.get("meta_json", {}).get("result_sets", [])
    kwics = set([i for i, r in enumerate(rs, start=1) if r.get("type") == "plain"])
    counts: Counter[int] = Counter()
    to_use: int = next((int(i[0]) for i in prev_results if int(i[0]) in kwics), -2)
    added: Counter[int] = Counter()

    if to_use == -2:
        return out

    for res in prev_results:
        key = int(res[0])
        rest = res[1]
        if key != to_use:
            continue
        counts[key] += 1
        if offset > 0 and counts[key] - 1 < offset:
            continue
        if total >= 0 and added[key] >= total:
            continue
        seg_ids.add(rest[0])
        added[key] += 1

    return cast(list[str] | list[int], list(sorted(seg_ids)))


def _get_associated_query_job(
    depends_on: str | list[str],
    connection: ArqRedis | AsyncRedis,
) -> Job:
    """
    Helper to find the query job associated with sent job
    """
    if isinstance(depends_on, list):
        depends_on = depends_on[-1]
    depended = Job(depends_on, connection)
    return depended


def _sanitize_corpus_name(corpus_name: str) -> str:
    cn = re.sub(r"\W", "_", corpus_name)
    cn = re.sub(r"_+", "_", cn)
    return cn.lower()


def _schema_from_corpus_name(corpus_name: str, project_id: str) -> str:
    PSQL_NAMEDATALEN = int(os.getenv("PSQL_NAMEDATALEN", 64))

    tmp_name = _sanitize_corpus_name(corpus_name)
    while (
        len(tmp_name) > 1
        and len(
            str.encode(
                schema_name := re.sub(
                    "-", "", re.sub(r"_+", "_", tmp_name + "_" + project_id)
                )
            )
        )
        > PSQL_NAMEDATALEN - 5  # Leave some room for the version suffix
    ):
        tmp_name = tmp_name[0:-1]
    return schema_name


def format_query_params(
    query: str, params: dict[str, int | str]
) -> tuple[str, tuple[int | str, ...]]:
    """
    Helper to allow for sqlalchemy format query with asyncpg
    """
    if isinstance(params, tuple):
        return query, params
    out = []
    n = 1
    if not isinstance(params, dict):
        return query, params
    for k, v in params.items():
        in_query = f":{k}"
        if in_query in query:
            query = query.replace(in_query, f"${n}")
            n += 1
            out.append(v)
    return query, tuple(out)


def range_to_array(sql_ref: str) -> str:
    return f"jsonb_build_array(lower({sql_ref}), upper({sql_ref}))"


def _layer_contains(config: CorpusConfig, parent: str, child: str) -> bool:
    conf_layers: dict = config.get("layer", {})
    child_layer = conf_layers.get(child)
    parent_layer = conf_layers.get(parent)
    if not child_layer or not parent_layer:
        return False
    while parent_layer and (parents_child := parent_layer.get("contains")):
        if parents_child == child:
            return True
        parent_layer = conf_layers.get(parents_child)
    return False


def _get_iso639_3(lang: str) -> str:
    if lang == "en":
        return "eng"
    if lang == "de":
        return "deu"
    if lang == "fr":
        return "fra"
    if lang == "it":
        return "ita"
    if lang == "rm":
        return "roh"
    if lang == "ro":
        return "ron"
    if lang == "gs":
        return "gsw"
    if lang == "und":
        return "und"
    return ""


def _generate_batches(n_batches: int, basename: str, size: int) -> dict[str, int]:
    """
    We can create batchnames if we know three things:

    total number of batches
    the prefix of the table name
    the total size of the corpus
    """
    batches: dict[str, int] = {}
    if n_batches < 2:
        named = basename.replace("<batch>", "") + "0"
        return {named: size}
    for i in range(1, n_batches):
        if i + 1 == n_batches and n_batches > 1:
            name = "rest"
        else:
            name = str(i)
        batch = basename.replace("<batch>", name)
        size = int(size / 2 if name != "rest" else size)
        batches[batch] = int(size)
    return batches


def _get_batches(config: CorpusConfig) -> dict[str, int]:
    """
    Get a dict of batch_name: size for a given corpus
    """
    batches: dict[str, int] = {}
    counts: dict[str, int] = config.get("token_counts", {})
    try:
        mapping = (
            config.get("mapping", {}).get("layer", {}).get(config.get("token", ""))
        )
    except (KeyError, TypeError):
        return counts
    if not mapping:
        return counts
    if "partitions" in mapping:
        for lang, details in mapping["partitions"].items():
            basename = details["relation"]
            if "<language>" in basename:
                basename = basename.replace("<language>", lang)
            count_key = basename.replace("<batch>", "0").lower()
            size = next(v for k, v in counts.items() if k.lower() == count_key)
            n_batches = details["batches"]
            more = _generate_batches(n_batches, basename, size)
            batches.update(more)
    else:
        n_batches = mapping["batches"]
        name = mapping["relation"]
        count_key = name.replace("<batch>", "0").lower()
        try:
            size = next(v for k, v in counts.items() if k.lower() == count_key)
        except:
            size = sum(v for v in counts.values())
        more = _generate_batches(n_batches, name, size)
        batches.update(more)
    if not batches:
        return counts
    return batches


def _determine_language(batch: str) -> str | None:
    """
    Helper to find language from batch
    """
    batch = batch.rstrip("0123456789")
    if batch.endswith("rest"):
        batch = batch[:-4]
    for lan in ["de", "en", "fr", "ca", "it"]:
        if batch.endswith(f"_{lan}"):
            return lan
    return None


def _get_batch_suffix(batch: str, n_batches: int = 2) -> str:
    if batch and n_batches > 1:
        batchsuffix = re.match(r".+?(\d+|rest)$", batch)
        if batchsuffix:
            return batchsuffix.group(1)
    return "0"


def _get_mapping(layer: str, config: Any, batch: str, lang: str) -> dict[str, Any]:
    if layer.lower() == batch.lower():
        layer = config["firstClass"]["token"]
    mapping: dict = config["mapping"]["layer"].get(layer, {})
    if "partitions" in mapping and lang:
        mapping = mapping["partitions"].get(lang, {})
    return mapping


def _get_table(layer: str, config: Any, batch: str, lang: str) -> str:
    table = _get_mapping(layer, config, batch, lang).get("relation", layer)
    # Use batch suffixes if layer == batch (token) or if we're working with segments
    if layer.lower() == batch.lower() or layer.lower() in (
        config["segment"].lower(),
        config["token"].lower(),
    ):
        token_mapping = _get_mapping(config["token"], config, batch, lang)
        n_batches = token_mapping.get("batches", 1)
        batch_suffix: str = _get_batch_suffix(batch, n_batches=n_batches)
        if table.endswith("<batch>"):
            table = table[:-7]
        table += batch_suffix
    return table


def _get_all_attributes(layer: str, config: Any, lang: str = "") -> dict:
    """
    Look up the config to get all the attributes of a given layer (name + props)
    including those of the passed language partition or all partitions
    """
    if layer not in config["layer"]:
        return {}
    main_attrs: dict = config["layer"][layer].get("attributes", {})
    ret = {
        k: v for k, v in main_attrs.items() if k != "meta" or not isinstance(v, dict)
    }
    if isinstance(main_attrs.get("meta", ""), dict):
        ret.update({k: v for k, v in main_attrs["meta"].items()})
    if config["layer"][layer].get("layerType") == "relation":
        for k, v in main_attrs.items():
            if not v.get("entity", "") in config["layer"]:
                continue
            ret.pop(k, None)
            ret[v.get("name", "")] = v
    partitions = config["mapping"]["layer"].get(layer, {}).get("partitions", {})
    if partitions:
        if lang and lang not in partitions:
            return ret
        lkey = f"{layer}@{lang}"
        if lang and lkey in config["layer"]:
            ret.update({k: v for k, v in _get_all_attributes(lkey, config).items()})
        if not lang:
            ret.update(
                {
                    k: v
                    for lg in partitions
                    for k, v in _get_all_attributes(f"{layer}@{lg}", config).items()
                }
            )
    return ret


def _get_all_labels(json_query: dict | list) -> dict[str, str]:
    """
    Recursively scan the JSON query and return all the label to layer mappings
    """
    ret = {}
    is_list = isinstance(json_query, list)
    for k in json_query:
        v = k if is_list else json_query[k]
        if isinstance(v, dict) and "label" in v:
            ret[v["label"]] = v.get("layer", "")
        if isinstance(v, (dict, list)):
            ret.update(_get_all_labels(v))
    return ret


def _time_remaining(status: str, total_duration: float, use: float) -> float:
    """
    Helper to estimate remaining time for a job
    """
    if status == "finished":
        return 0.0
    if use <= 0.0:
        return 0.0
    timed = (total_duration * (100.0 / use)) - total_duration
    return max(0.0, round(timed, 3))


def _sign_payload(
    payload: dict[str, Any] | JSONObject | SentJob,
    kwargs: dict[str, Any] | SentJob,
) -> None:
    to_export = kwargs.get("to_export")
    kwargs_to_payload_keys = (
        "user",
        "room",
        "total_results_requested",
        "offset",
        "full",
    )
    for k in kwargs_to_payload_keys:
        if k not in kwargs:
            continue
        payload[k] = kwargs[k]  # type: ignore
    if to_export:
        payload["to_export"] = to_export
    else:
        payload.pop("to_export", None)


def msg_id_for_pub() -> str:
    uid = uuid4()
    return f"pubsub::msg::{uid}"


async def _sharepublish_msg(message: JSONObject | str | bytes, msg_id: str) -> None:
    """
    Connect to the shared redis instance (if it exists) and call _publish_msg on it
    """
    shared_connection = get_shared_redis()

    await _publish_msg(shared_connection, message, msg_id)


async def _publish_msg(
    connection: ArqRedis | AsyncRedis | Redis,
    message: JSONObject | str | bytes,
    msg_id: str,
) -> None:
    """
    Store a message with msg_id as key, and notify listener
    """
    if not isinstance(message, (str, bytes)):
        message = json.dumps(message, cls=CustomEncoder)
    if isinstance(connection, Redis):
        connection.set(msg_id, message)
        connection.expire(msg_id, MESSAGE_TTL)
        connection.publish(PUBSUB_CHANNEL, json.dumps({"msg_id": msg_id}))
    else:
        await connection.set(msg_id, message)
        await connection.expire(msg_id, MESSAGE_TTL)
        await connection.publish(PUBSUB_CHANNEL, json.dumps({"msg_id": msg_id}))
    return None


def hasher(arg):
    str_arg = json.dumps(arg)
    return md5(str_arg.encode("utf-8")).digest().hex()


def range_from_str(inp: str) -> range:
    return range(*json.loads(inp.replace(")", "]")))


def _parent_of(config: CorpusConfig, child: str, parent: str) -> bool:
    return _layer_contains(config, parent, child)


def _is_anchored(entity: dict, config: dict, anchor: str) -> bool:
    if "anchoring" in entity:
        return entity["anchoring"].get(anchor, False)
    if any(x for x in entity.get("anchoring", {}).values()):
        return False  # if *other* anchors are True, this one is False
    if entity.get("contains", "") in config.get("layer", {}):
        return _is_anchored(config["layer"][entity["contains"]], config, anchor)
    return False


def _is_char_anchored(entity: dict, config: dict) -> bool:
    return _is_anchored(entity, config, "stream")


def _is_time_anchored(entity: dict, config: dict) -> bool:
    return _is_anchored(entity, config, "time")


def _is_xy_anchored(entity: dict, config: dict) -> bool:
    return _is_anchored(entity, config, "location")


def _default_tracks(config: CorpusConfig) -> dict:
    ret: dict = {}
    segment: str = config["firstClass"]["segment"]
    ret["layers"] = {segment: {}}
    return ret


def _get_query_batches(
    config: dict,
    languages: list[str],
) -> list[list[str | int]]:
    """
    Get a list of tuples in the format of (batch_suffix, size) to be queried
    """
    out: list[list[str | int]] = []
    all_languages = ["en", "de", "fr", "ca", "it", "rm"]
    all_langs = tuple([f"_{la}" for la in all_languages])
    langs = tuple([f"_{la}" for la in languages])
    batches = config.get("_batches", config.get("batches", {}))
    for name, size in batches.items():
        stripped = name.rstrip("0123456789")
        if stripped.endswith("rest"):
            stripped = stripped[:-4]
        if not stripped.endswith(langs) and stripped.endswith(all_langs):
            continue
        out.append([name, size])
    return sorted(out, key=lambda x: x[-1])


def get_corpus_int_range(config: dict | CorpusConfig) -> str:
    # For now this is exception based, but the corpus config will include a flag in the future
    return (
        "int8range"
        if re.match(r"^(swissdox_|open_subtitles_en)\d*$", config["schema_path"])
        else "int4range"
    )


def are_prep_segs_ordered(config: dict | CorpusConfig) -> bool:
    # For now this is a one-case exception, but the corpus config will include a flag in the future
    return (
        True
        if config.get("isSwissdox") and config["schema_path"] == "swissdox_2"
        else False
    )


def is_prepared_annotation(config: dict, layer: str) -> bool:
    tokname, segname = (config["firstClass"][x] for x in ("token", "segment"))
    if layer == segname:
        return False
    if layer not in config["layer"]:
        return False
    if config["layer"][layer].get("contains") == tokname:
        return True
    return False


def get_aligned_annotations(
    config: dict,
    batch_name: str,
    lang: str,
    main_from: str,
    anchor: str = "stream",
    contains: bool = True,
    media: bool = True,
    add: tuple[str, str] | None = None,
    include: dict = {},
    exclude: dict = {},
    pointer_global_attributes: bool = False,
) -> str:
    """
    Gets all the annotations aligned on the provided anchor.
    The main_from should select the provided anchor too.
    If selecing more than just the anchor, use add to carry over the selection:
    use x to refer to the CTE and provide an alias as the second member.
    Example:
        get_aligned_annotations(
            config, batch_name, lang,
            "SELECT s.char_range, s.segment_id FROM segment0 s LIMIT 1",
            add=("x.segment_id", "sid")
        )
    """
    schema = config["schema_path"]
    has_media = config.get("meta", config).get("mediaSlots", {})
    sqlc = SQLCorpus(config, schema, batch_name, lang)
    anchor_map = {"stream": "char_range", "time": "frame_range", "location": "xy_box"}
    anchor_col = anchor_map[anchor]
    legal_layers = {
        l: 1
        for l in config["layer"]
        if not include
        and not exclude
        or include
        and l in include
        or exclude
        and exclude.get(l, 1)
    }
    layers: dict[str, tuple[str, str]] = {}
    for ln, lp in config["layer"].items():
        if ln not in legal_layers or not _is_anchored(lp, config, anchor):
            continue
        layers[ln] = ("anchor", anchor)
        if not contains or not lp.get("contains"):
            continue
        child, parent = lp["contains"], ln
        while child:
            if child in legal_layers and child not in layers:
                layers[child] = ("contains", parent)
            parent = child
            child = config["layer"][child].get("contains")
    layer_ctes: dict = {}
    for layer, (how, container) in layers.items():
        layer_props = config["layer"][layer]
        layer_ref = sqlc.layer(layer, layer, pointer=True)
        layer_selects = {}
        layer_joins = {}
        for anc in ("stream", "time", "location"):
            if not _is_anchored(layer_props, config, anc):
                continue
            anc_ref = sqlc.anchor(layer, layer, anc)
            layer_selects[anchor_map[anc]] = anc_ref.ref
        anc_to_use = anchor
        overlapper = sql_str("{}.{}", "x", anchor_col)
        if how == "contains":
            anc_to_use = next(
                a
                for a in anchor_map
                if all(
                    _is_anchored(x, config, a)
                    for x in (layer_props, config["layer"][container])
                )
            )
            container_anchor_ref = sqlc.anchor(container, container, anc_to_use)
            overlapper = container_anchor_ref.ref
        layer_anchor_ref = sqlc.anchor(layer, layer, anc_to_use)
        lar_tab, lar_conds = next(
            (t, conds) for t, conds in layer_anchor_ref.joins.items()
        )
        layer_joins[lar_tab] = {
            **lar_conds,
            **{f"{layer_anchor_ref} && {overlapper}": 1},
        }
        meta_attrs = layer_props.get("attributes", {}).get("meta", {})
        for attr_name, attr_props in _get_all_attributes(layer, config, lang).items():
            if attr_name in exclude.get(layer, {}):
                continue
            if include and (
                layer not in include
                or (include[layer] and attr_name not in include[layer])
            ):
                continue
            if attr_props.get("type") == "vector":
                continue
            attr_ref = sqlc.attribute(layer, layer, attr_name)
            attr_alias = attr_ref.alias
            to_select = ""
            is_meta = attr_name in meta_attrs
            if pointer_global_attributes and attr_props.get("ref"):
                layer_selects[attr_name] = sql_str("{}.{}", layer, f"{attr_name}_id")
                continue
            if is_meta:
                attr_ref = sqlc.attribute(layer, layer, "meta")
                attr_alias = f"{layer}_meta"
            for tab, conds in attr_ref.joins.items():
                layer_joins[tab] = {**layer_joins.get(tab, {}), **{c: 1 for c in conds}}
            if attr_props.get("type") == "labels" and not is_meta:
                nbit = attr_props.get("nlabels", 1)
                labels_map = _get_mapping(layer, config, batch_name, lang)
                attr_map = labels_map.get("attributes", {}).get(attr_name, {})
                labels_rel = attr_map.get("name", f"{layer}_labels")
                labels_tab = sql_str("{}.{} {}", schema, labels_rel, attr_ref.alias)
                labels_cond = sql_str(
                    f"get_bit({attr_ref}, {nbit-1}-{LR}.bit) > 0", attr_ref.alias
                )
                to_select = (
                    sql_str("ARRAY(SELECT {}.label", attr_ref.alias)
                    + f" FROM {labels_tab} WHERE {labels_cond})"
                )
            else:
                to_select = attr_ref.ref + (
                    f"::jsonb->{literal_sql(attr_name)}" if is_meta else ""
                )
            layer_selects[attr_name] = to_select or sql_str("{}", attr_alias)
        if media and has_media and layer == config["firstClass"]["document"]:
            doc_media_ref = sqlc.not_attribute(layer, layer, "media", cast="::jsonb")
            doc_name_ref = sqlc.not_attribute(layer, layer, "name", cast="::text")
            layer_selects["media"] = doc_media_ref.ref
            layer_selects["name"] = doc_name_ref.ref
        layer_ctes[layer] = {
            "selects": layer_selects,
            "joins": layer_joins,
            "id": layer_ref.ref,
            "how": how,
            "container": container,
        }
    withes = []
    unions = []
    x_tab = sql_str("{}", "x")
    for layer in sorted(layer_ctes, key=lambda x: layer_ctes[x]["how"]):
        seljoi = layer_ctes[layer]
        select_in_with = ",".join(
            aref + sql_str(" AS {}", aname) for aname, aref in seljoi["selects"].items()
        )
        layer_id = sql_str("{}", f"{layer}_id")
        select_in_with = f"{seljoi['id']} AS {layer_id}" + (
            f",{select_in_with}" if select_in_with else ""
        )
        if add:
            select_in_with = add[0] + sql_str(" AS {}", add[1]) + f", {select_in_with}"
        from_in_with = (
            x_tab if seljoi["how"] == "anchor" else sql_str("{}", seljoi["container"])
        )

        group_by = {layer_id: 1}
        joins = []
        pattern_tab = sql_str(" {}$", ".+?")
        pattern_att = sql_str("{}", ".+?")
        for tab, conds in seljoi["joins"].items():
            joins.append(f"{tab} ON {' AND '.join(c for c in conds)}")
            if tab.endswith(sql_str(" {}", layer)):
                continue
            tab_name = (re.search(pattern_tab, tab) or (None,))[0]
            if not tab_name:
                continue
            for c in conds:
                m = re.findall(rf"{tab_name[1:]}\.{pattern_att}", c)
                if not m:
                    continue
                group_by.update({x: 1 for x in m})

        if layer == config["firstClass"]["token"]:
            # Special case: tokens don't have token_id as their PK but (token_id, segment_id)
            seg_ref = sql_str(
                "{}.{}", layer, config["firstClass"]["segment"].lower() + "_id"
            )
            group_by[seg_ref] = 1

        formed_joins = "LEFT JOIN " + " LEFT JOIN ".join(joins) if joins else ""
        formed_group_by = ",".join(g for g in group_by)

        withes.append(
            sql_str("{}", layer)
            + f" AS (SELECT {select_in_with} FROM {from_in_with}{formed_joins} GROUP BY {formed_group_by})"
        )
        build_objects: list[list[str]] = []
        for n, aname in enumerate(seljoi["selects"]):
            if n % 50 == 0:
                build_objects.append([])
            build_object = build_objects[-1]
            build_object.append(
                literal_sql(aname) + "," + sql_str("{}.{}", layer, aname)
            )
        formed_build_objects = " || ".join(
            f"jsonb_build_object({','.join(x)})" for x in build_objects
        )
        array_to_select = f"{literal_sql(layer)},{layer_id},{formed_build_objects}"
        if add:
            array_to_select = f"{sql_str('{}',add[1])},{array_to_select}"
        unions.append(
            f"SELECT jsonb_build_array({array_to_select}) AS res FROM {sql_str('{}', layer)}"
        )
    return """WITH {x_tab} AS ({main_from}),
{withes}
{unions}""".format(
        x_tab=x_tab,
        main_from=main_from,
        withes=",\n".join(withes),
        unions="\nUNION ALL ".join(unions),
    )


def get_segment_meta_script(
    config: dict, languages: list[str], batch_name: str, context: str | None = None
) -> tuple[str, list[str]]:
    schema = config["schema_path"]
    layers: dict = config["layer"]
    doc: str = config["document"]
    seg: str = config["segment"]
    tok: str = config["token"]
    lang = languages[0] if languages else ""

    ori_batch_name = batch_name
    batch_name = f"{tok.lower()}0"

    seg_table = _get_table(seg, config, batch_name, lang)
    if not seg_table:
        underlang = f"_{lang}" if lang else ""
        seg_table = f"{seg}{underlang}"
    seg_table_batch = _get_table(seg, config, ori_batch_name, lang)
    if not seg_table_batch:
        underlang = f"_{lang}" if lang else ""
        seg_table_batch = f"{seg}{underlang}"
    seg_id = sql_str("{}", f"{seg.lower()}_id")

    # SEGMENT
    annotations: str = (
        ", ps.annotations"
        if any(p.get("contains", "") == tok for l, p in layers.items() if l != seg)
        else ", jsonb_build_object() AS annotations"
    )
    seg_mapping = _get_mapping(seg, config, batch_name, lang)
    ctx_table = sql_str(
        "{}", _get_table(context or doc, config, batch_name, lang).lower()
    )
    irange: str = get_corpus_int_range(config)
    s2conds = (
        ""
        if context
        else f" AND s2.char_range && {irange}(lower(s1.char_range) - 2, upper(s1.char_range) + 2)"
    )
    prep_table: str = seg_mapping.get("prepared", {}).get(
        "relation", f"prepared_{seg_table}"
    )
    prep_cte: str = f"""SELECT DISTINCT ps.{seg_id}, ps.id_offset, ps.content{annotations}, s2.char_range
        FROM {schema}.{seg_table_batch} s1
        JOIN {schema}.{ctx_table} c ON c.char_range @> s1.char_range
        JOIN {schema}.{seg_table} s2 ON c.char_range @> s2.char_range{s2conds}
        JOIN {schema}.{prep_table} ps ON ps.{seg_id} = s2.{seg_id}
        WHERE s1.{seg_id} = ANY(:sids)
        ORDER BY s2.char_range"""
    preps_annotations = ", preps.annotations" if annotations else ""

    if are_prep_segs_ordered(config):
        # Use order_n instead if it exists, it goes much faster than char_range
        prep_cte = f"""SELECT DISTINCT ps.{seg_id}, ps.id_offset, ps.content{annotations}, s2.char_range
            FROM {schema}.{seg_table_batch} s1
            JOIN {schema}.{ctx_table} c ON c.char_range @> s1.char_range
            JOIN {schema}.{prep_table} p ON p.{seg_id} = s1.{seg_id}
            JOIN {schema}.{prep_table} p2 ON (p2.order_n = p.order_n - 1) OR (p2.order_n = p.order_n + 1) OR (p2.order_n = p.order_n)
            JOIN {schema}.{seg_table} s2 ON s2.{seg_id} = p2.{seg_id} AND c.char_range @> s2.char_range
            JOIN {schema}.{prep_table} ps ON ps.{seg_id} = s2.{seg_id}
            WHERE s1.{seg_id} = ANY(:sids)
            ORDER BY s2.char_range"""

    # META
    exclude_meta: dict[str, Any] = {
        ln: {} for ln in layers if is_prepared_annotation(config, ln) or ln == tok
    }

    meta_script = get_aligned_annotations(
        config,
        batch_name,
        lang,
        # f"SELECT s.char_range, s.{seg_id} FROM preps JOIN {schema}.{seg_table} s ON s.{seg_id} = preps.{seg_id}",
        # f"SELECT ps.char_range, ps.{seg_id} FROM preps ps WHERE ps.{seg_id} = ANY(:sids)",
        f"SELECT ps.char_range, ps.{seg_id} FROM preps ps",
        add=(sql_str("array_agg({}.", "x") + f"{seg_id})", "_sids"),
        exclude=exclude_meta,
    )
    meta_select_labels: dict = {}

    script = f"""WITH preps AS ({prep_cte}),
meta AS ({meta_script})
SELECT -1::int2 AS rstype, jsonb_build_array(preps.{seg_id}, preps.id_offset, preps.content{preps_annotations}, preps.char_range) FROM preps
UNION ALL
SELECT -2::int2 AS rstype, res FROM meta;
    """
    print("segment_meta_script", script)
    return script, [msl for msl in meta_select_labels]


async def copy_to_table(
    connection: Connection,
    table: str,
    source: BytesIO,
    schema: str,
    columns: list[str],
    timeout=0,
    force_delimiter: str | None = None,
    force_quote: str | None = None,
    force_escape: str | None = None,
) -> None:
    if timeout == 0:
        timeout = os.getenv("UPLOAD_TIMEOUT", 300)
    await connection.copy_to_table(
        table,
        source=source,
        schema_name=schema,
        columns=columns,
        delimiter=(force_delimiter or ","),
        quote=(force_quote or '"'),
        escape=(force_escape or force_quote or None),
        format="csv",
        timeout=timeout,
    )
    return None


def get_pending_invites(request: web.Request, subscriptions: list) -> dict:
    """
    Return a dict mapping corpus IDs to invites {title,corpus,emails}
    """
    ret = {}
    config = request.app["config"]
    subscriptions_map = {y["id"]: y for x in subscriptions for y in x["profiles"]}
    for cid, corpus in config.items():
        project_id = corpus.get("project_id", "")
        if project_id not in subscriptions_map:
            continue
        if not subscriptions_map[project_id].get("isAdmin"):
            continue
        request_id = f"request_invite::{cid}"
        existing_invites = json.loads(request.app["redis"].get(request_id) or "[]")
        if not existing_invites:
            continue
        corpus_name = corpus.get(
            "name", corpus.get("shortname", corpus.get("meta", {}).get("name", ""))
        )
        ret[cid] = {
            "title": subscriptions_map[project_id].get("title", ""),
            "corpus": {"name": corpus_name, "id": cid},
            "emails": existing_invites,
        }
    return ret


def move_media_files(cpath: str, corpus_dir: str) -> None:
    UPLOADS_PATH = os.getenv("TEMP_UPLOADS_PATH", "uploads")
    source_path = os.path.join(UPLOADS_PATH, cpath)
    media_path = os.environ.get("UPLOAD_MEDIA_PATH", "media")
    dest_path = os.path.join(media_path, corpus_dir)
    print(f"Moving media files from {source_path} to {dest_path}")
    if not os.path.exists(dest_path):
        os.makedirs(dest_path)
    for f in os.listdir(source_path):
        print("File in cpath", f)
        if not str(f).endswith(MEDIA_EXTENSIONS):
            continue
        basename = os.path.basename(f)
        shutil.move(
            os.path.join(source_path, basename), os.path.join(dest_path, basename)
        )
