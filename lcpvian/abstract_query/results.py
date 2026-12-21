import re

from functools import cmp_to_key
from psycopg import sql
from typing import Any, cast, Callable

from .constraint import _get_constraints, Constraint, Constraints, process_set
from .prefilter import Prefilter
from .sequence import SQLSequence
from .sequence_members import Sequence
from .typed import (
    QueryJSON,
    QueryPart,
    Joins,
    JSONObject,
    ConfigJSON,
    ResultMetadata,
    JSON,
    Details,
    RefInfo,
    SQLRef,
)
from .utils import (
    Config,
    QueryData,
    SQLCorpus,
    sql_str,
    _flatten_coord,
    _bound_label,
    _layer_contains,
    _label_layer,
    _get_underlang,
    _is_anchored,
    _parse_comparison,
    _parse_repetition,
)
from ..utils import _get_all_attributes

# TODO: add a count(DISTINCT resX.*) on each plain result table
# this way FE can detect differences and warn user about it
COUNTER = f"""
    res0 AS (SELECT 0::int2 AS rstype,
      jsonb_build_array(count(match_list.*))
       FROM match_list)

"""

ANCHORINGS = ("stream", "time", "location")

# Analysis functions along with their list of typed attributes and what should happen in _aggregate_results
ANALYSIS_FUNCTIONS: dict[str, tuple[list[str], str]] = {
    "frequency": ([], "aggregate"),
    "count": (["entity|attribute|layer", "partOf*"], "aggregate"),
    "total": (["layer"], "aggregate"),
    "min": (["math|attribute"], "min"),
    "max": (["math|attribute"], "max"),
    "avg": (["math|attribute"], "average"),
    "std": (["math|attribute"], "standard"),
}

LR = "{}"


class AnalysisFunction:
    """
    A class representing what's needed for an analysis function CTE
    """

    def __init__(self, i: int, r: "ResultsMaker", f: dict[str, Any], groups: list[SQLRef], parent: "AnalysisFunction | None" = None):
        self.i = i
        self.r = r.r
        self.f = f
        self.type: str = "aggregate"
        self.force_own_cte: bool = False
        self.name: str = ""
        self.groups: list[SQLRef] = []
        self.anaphors: list[SQLRef] = []
        self.tables: dict[str, int] = {}
        self.wheres: dict[str, int] = {}
        self.select: str = ""
        self.nested_fns: list[AnalysisFunction] = []
        self.parent: AnalysisFunction | None = parent

        name: list[str] = []
        if "functionName" in f:
            # Build the select string as "FN(ARG1, ARG2, etc)"
            fn = f["functionName"].rstrip("(")
            name.append(fn)
            args = f.get("arguments") or []
            assert fn in ANALYSIS_FUNCTIONS, AssertionError(
                f"Analysis function must be in {', '.join(ANALYSIS_FUNCTIONS)} (encountered {fn})"
            )
            arg_types, fn_type = ANALYSIS_FUNCTIONS[fn]
            self.type = fn_type
            min_len = len([x for x in arg_types if "*" not in x])
            max_len = len(arg_types)
            assert len(args) >= min_len and len(args) <= max_len, AssertionError(
                f"The function {fn} takes between {min_len} and {max_len} arguments, but {len(args)} were provided."
            )
            str_args: list[str] = []
            for na, a in enumerate(f["arguments"]):
                allowed_types = arg_types[na].split("|")
                atype = next(x for x in a) if isinstance(a, dict) else a.__class__
                type_error = f"The function {fn} does not accept an argument of type {atype} ('{a}') as its {na+1} argument"
                if isinstance(a, (str, int, float)):
                    assert "math" in allowed_types, AssertionError(type_error)
                    str_args.append(str(a))
                    name.append(str(a))
                    continue
                if "math" in a and isinstance(a["math"], (str, int, float)):
                    assert "math" in allowed_types, AssertionError(type_error)
                    str_args.append(str(a))
                    name.append(str(a))
                    continue
                if not isinstance(a, dict):
                    continue
                assert any(at in a for at in allowed_types), AssertionError(type_error)
                if "entity" in a:
                    elab = a["entity"]
                    elay = (self.r.label_layer.get(elab) or ("", ""))[0]
                    name.append(elab)
                    if fn == "count":
                        # COUNT AN ENTITY IN THIS COMBINATION: KEEP ALL GROUPS
                        #   SELECT count(DISTINCT x) FROM match_list GROUP BY (a0, a1, a2)
                        eref = self.refer("layer", elab, elay, pointer=True)
                        str_args.append("DISTINCT {" + eref.alias + "}")
                        self.groups = [*groups]
                    elif fn == "total":
                        raise AssertionError("Cannot apply total on an entity")
                        # OBSOLETE: REVISED THE MEANING OF TOTAL
                        # # TOTAL OF ENTITY: DON'T GROUP BY ANY OF THIS ENTITY'S ATTRIBUTES
                        # #   SELECT count(DISTINCT x) FROM match_list GROUP BY (a0)
                        # assert any(elab == g.entity for g in groups), AssertionError(
                        #     "Can only apply total to an entity that appears in attributes"
                        # )
                        # eref = self.refer("layer", elab, elay, pointer=True)
                        # str_args.append("DISTINCT {" + eref.alias + "}")
                        # self.groups = [g for g in groups if g.entity != elab]
                elif "attribute" in a:
                    # ANY FUNCTION ON AN ATTRIBUTE KEEPS ALL GROUPS
                    #   SELECT fn(DISTINCT ent.att) FROM match_list GROUP BY (a0, a1, a2)
                    self.groups = [*groups]
                    assert "." in a["attribute"], AssertionError(
                        f"Invalid attribute reference: {a['attribute']}"
                    )
                    _, _, eref = r.parse_attribute(a)
                    self.anaphors.append(eref)
                    str_args.append("DISTINCT {" + eref.alias + "}")
                    name.append(a["attribute"].replace(".", "_"))
                    continue
                elif "layer" in a:
                    # COUNT OF LAYER ENTITIES: NO GROUPS AT ALL
                    #   SELECT count(*) FROM schema.token1 [ CROSS JOIN (SELECT range_agg(DISTINCT po_anchor) AS anchor FROM match_list) m ]
                    self.groups = []
                    assert fn in ("count", "total"), AssertionError(
                        "A layer can only be referenced form within the 'count' or the 'total' function"
                    )
                    self.force_own_cte = True
                    self.r.is_simple_stats = False
                    elay = a["layer"]
                    part_of: list[dict[str, str]] | None = (
                        None
                        if na + 1 >= len(f["arguments"])
                        else f["arguments"][na + 1]["partOf"]
                    )
                    part_of_lab = next(f"_{v}" for v in part_of[0].values()) if part_of else ""
                    elab = elay.lower() + part_of_lab
                    name.append(elab)
                    eref = self.r.sql.layer(elab, elay, pointer=True)
                    for t, conds in eref.joins.items():
                        self.tables[t] = 1
                        if conds:
                            self.wheres[" AND ".join(conds)] = 1
                    str_args.append(sql_str("{}", eref.alias))
                    if fn == "total":
                        # No grouping, no part of
                        continue
                    for g in groups:
                        glay = (self.r.label_layer.get(g.entity) or ("", ""))[0]
                        if not glay:
                            continue
                        if not _layer_contains(r.config, glay, elay):
                            continue
                        gref = self.r.sql.layer(g.entity, glay, pointer=True)
                        gtable = next(t for t in gref.joins)
                        self.tables[gtable] = 1
                        if elay == r.token and glay == r.segment:
                            eseg = self.r.sql.layer(elab, r.segment, pointer=True)
                            gseg = self.r.sql.layer(g.entity, r.segment, pointer=True)
                            self.wheres[f"{eseg} = {gseg}"] = 1
                        else:
                            conf_lay = cast(dict[str,dict], r.config["layer"])
                            eancs = conf_lay[elay].get("anchoring") or {"stream": True}
                            gancs = conf_lay[glay].get("anchoring") or {"stream": True}
                            anc = next(a for a in ("time", "stream", "location") if eancs[a] and gancs[a])
                            eanc = self.r.sql.anchor(elab, elay, anc)
                            ganc = self.r.sql.anchor(g.entity, glay, anc)
                            self.wheres[f"{ganc} && {eanc}"] = 1
                        self.groups.append(g)
                    if part_of is not None:
                        po: dict[str, str] = part_of[0]
                        anc = next(k for k in po).removeprefix("partOf").lower()
                        eanc = self.r.sql.anchor(elab, elay, anc)
                        polab = next(v for v in po.values())
                        polay = (self.r.label_layer.get(polab) or ("", ""))[0]
                        poref = self.r.sql.layer(polab, polay, pointer=True)
                        self.tables[next(j for j in poref.joins)] = 1
                        self.wheres[f"{poref} IN (SELECT DISTINCT {poref.alias} FROM fixed_parts)"] = 1
                        poanc = self.refer("anchor", polab, polay, anc)
                        cond = poanc.ref + " && " + eanc.ref
                        self.wheres[cond] = 1
                        # Break here to prevent processing partOf separately
                        break
                else:
                    # THE FUNCTION ARGUMENT IS COMPLEX: HOPE THAT RECURSION TAKES CARE OF IT
                    embedded_function = AnalysisFunction(self.i, r, a, groups, parent=self)
                    self.extend_group(embedded_function.groups)
                    self.anaphors += embedded_function.anaphors
                    str_args.append(embedded_function.select)
                    name.append(embedded_function.name)
            self.select = ("count" if fn == "total" else fn) + "(" + ",".join(str_args) + ")"
            if fn == "frequency":  # special case
                self.select = "count(*)"
                self.groups = [*groups]
        elif "math" in f:
            if isinstance(f["math"], str):
                self.select = f["math"]
            else:
                # TODO: REVISE CTE LOGIC
                # MATH OPERATION count(t) / total(t) NEEDS TWO DIFFERENT CTEs!
                op = f["math"]["operation"]
                left = op["left"].get("function", op["left"])
                right = op["right"].get("function", op["right"])
                left_fn = AnalysisFunction(self.i, r, left, groups, parent=self)
                right_fn = AnalysisFunction(self.i, r, right, groups, parent=self)
                left_fn_cte = f"res{i}_{left_fn.name}"
                right_fn_cte = f"res{i}_{right_fn.name}"
                self.nested_fns += [left_fn, right_fn]
                left_fn_select = left_fn.select
                right_fn_select = right_fn.select
                if left_fn.force_own_cte:
                    left_fn_select = sql_str("{}.{}", left_fn_cte, "v0")
                    if left_fn.groups:
                        left_fn_select = f"MIN({left_fn_select})"
                if right_fn.force_own_cte:
                    right_fn_select = sql_str("{}.{}", right_fn_cte, "v0")
                    if right_fn.groups:
                        right_fn_select = f"MIN({right_fn_select})"
                self.select = f"1.0 * {left_fn_select} {op['operator']} {right_fn_select}"
                self.anaphors += left_fn.anaphors
                self.anaphors += right_fn.anaphors
                self.extend_group([*left_fn.groups, *right_fn.groups])
                if left_fn.force_own_cte:
                    self.tables[left_fn_cte] = 1
                else:
                    self.tables.update(left_fn.tables)
                    self.wheres.update(left_fn.wheres)
                if right_fn.force_own_cte:
                    self.tables[right_fn_cte] = 1
                else:
                    self.tables.update(right_fn.tables)
                    self.wheres.update(right_fn.wheres)
                name.append(f"{left_fn.name}_{op['operator']}_{right_fn.name}")
        else:
            raise AssertionError(f"Invalid function to analysis ({f})")

        self.name = "_".join(name)

    def extend_group(self, groups: list[SQLRef]):
        for g in groups:
            if g in self.groups:
                continue
            self.groups.append(g)

    def refer(self, method: str, lab: str, lay: str, *args, **kwargs) -> SQLRef:
        """
        Get a SQLRef as specified and add it to self.anaphors at the same time
        """
        ref_builder: Callable = getattr(self.r.sql, method)
        ref: SQLRef = ref_builder(lab, lay, *args, **kwargs)
        self.anaphors.append(ref)
        return ref


class ResultsMaker:
    """
    A class to manage the creation of results SQL, data and metadata
    """

    def __init__(
        self, query_json: QueryJSON, conf: Config, all_refs: dict[str, list[str]]
    ) -> None:
        self.conf: Config = conf
        self.config: ConfigJSON = conf.config
        self.schema: str = conf.schema
        self.lang: str = conf.lang or ""
        self.batch: str = conf.batch
        self.segment = cast(str, self.config["segment"])
        self.token = cast(str, self.config["token"])
        self.document = cast(str, self.config["document"])
        self.conf_layer = cast(JSONObject, self.config["layer"])
        self.r = QueryData()
        self.r.all_refs = all_refs
        self.r._sql_corpus = SQLCorpus(self.config, self.schema, self.batch, self.lang)
        tmp_label_layer = _label_layer(query_json.get("query", query_json))
        new_query_json = cast(dict, self.r.add_labels(query_json, tmp_label_layer))
        lifted_quants = cast(list, self.lift_quantifiers(new_query_json["query"]))
        lifted_conjs = self.lift_conjunctions(lifted_quants)
        # Make sure root logicalExpressions are introduced as constraints
        query_json["query"] = [
            {"constraint": x} if "logicalExpression" in x else x for x in lifted_conjs
        ]
        self.query_json = query_json
        self.r.label_layer = _label_layer(self.query_json.get("query", self.query_json))
        self._n = 1
        self._underlang = _get_underlang(self.lang, self.config)

    def lift_conjunctions(self, query_list: list) -> list:
        return [  # lift and flatten conjunctions
            y
            for x in query_list
            for y in (
                _flatten_coord(
                    x["constraint"]["logicalExpression"]["args"], operator="AND"
                )
                if x.get("constraint", {})
                .get("logicalExpression", {})
                .get("naryOperator")
                == "AND"
                else [x]
            )
        ]

    def lift_quantifiers(self, query_obj: dict | list) -> dict | list:
        ret_obj: dict | list = (
            {} if isinstance(query_obj, dict) else [None for _ in range(len(query_obj))]
        )
        for n, k in enumerate(query_obj):
            v = query_obj[k] if isinstance(query_obj, dict) else k
            i = k if isinstance(query_obj, dict) else n
            if isinstance(v, list):
                ret_obj[i] = self.lift_quantifiers(v)
                continue
            elif not isinstance(v, dict):
                ret_obj[i] = v
                continue
            if "quantification" in v:
                quan_obj = cast(dict[str, Any], v["quantification"])
                quantor = quan_obj.get("quantifier", "")
                if quantor.endswith(("EXISTS", "EXIST")):
                    if quantor.startswith(("~", "!", "NOT", "¬")):
                        quantor = "NOT EXISTS"
                    else:
                        quantor = "EXISTS"
                    key_to_lift = next(
                        (x for x in ("unit", "sequence") if x in quan_obj), None
                    )
                    if key_to_lift:
                        v = {x: y for x, y in quan_obj.items() if x == key_to_lift}
                        v[key_to_lift]["quantor"] = quantor
            ret_obj[i] = self.lift_quantifiers(v)
        return ret_obj

    def add_query_entities(self, query_json: dict[str, Any]) -> None:
        """
        Look through the query part of the JSON and add entities to the entities list
        """
        query = query_json.get("query", [query_json])
        labels_so_far: set[str] = {e for e in self.r.entities}
        for obj in query:
            if "sequence" in obj:
                seq: Sequence = Sequence(self.r, self.conf, obj)
                sqlseq: SQLSequence = SQLSequence(seq)
                sqlseq.categorize_members()
                for t, _, _, _ in sqlseq.fixed_tokens:
                    original_label: str = cast(str, t.obj["unit"].get("label", ""))
                    if original_label:
                        self.r.entities.add(original_label)
                        if original_label in self.r.label_layer:
                            self.r.label_layer[t.internal_label] = self.r.label_layer[
                                original_label
                            ]
                self.r.sqlsequences.append(sqlseq)
                labels_so_far = labels_so_far.union(
                    {x for x in sqlseq._sequence_references}
                )
                labels_so_far = labels_so_far.union(
                    {x for x in sqlseq._internal_references}
                )
                labels_so_far = labels_so_far.union(
                    {x for x in sqlseq._internal_references.values()}
                )

            elif "logicalExpression" in obj:
                coord = obj["logicalExpression"]
                for arg in coord["args"]:
                    self.add_query_entities(arg)
            elif "unit" in obj:
                unit = obj["unit"]
                layer = obj["unit"].get("layer") or "__internal"
                unit["label"] = unit.get("label") or self.r.unique_label(
                    layer=layer, obj=obj
                )
                if cast(
                    str, unit.get("layer", "")
                ).lower() == self.token.lower() and cast(str, unit.get("label", "")):
                    lab: str = unit["label"].lower()
                    self.r.entities.add(lab)
        return None

    def add_set_objects(self, query_json: dict[str, Any]) -> None:
        """
        Look through the query part of the JSON and add set objects to the objects list
        """
        query = query_json.get("query", [query_json])
        for obj in query:
            if "sequence" in obj:
                seq = obj["sequence"]
                for member in seq["members"]:
                    self.add_set_objects(member)
            elif "set" in obj and cast(str, cast(dict, obj["set"]).get("label", "")):
                self.r.set_objects.add(cast(str, obj["set"]["label"]))
        return None

    def find_set(self, label) -> dict | None:
        for obj in self.query_json["query"]:
            if not isinstance(obj, dict):
                continue
            for k, v in obj.items():
                if not isinstance(v, dict):
                    continue
                if k == "set" and v.get("label") == label:
                    return v
        return None

    def make_constrained_n_gram(
        self,
        selects,
        unit_table,
        attribs,
        tables,
        wheres,
        groups,
        cst_args,
        cst_kwargs,
    ) -> None:
        sql_corpus = cast(SQLCorpus, self.r._sql_corpus)
        query = self.query_json["query"]
        sequence = next(x for x in query if "sequence" in x)["sequence"]
        members = cast(dict, sequence).get("members", [])
        ngram_cte = ""
        ngram_selects = []
        ngram_table = ""
        main_wheres = {}
        main_replaces = {}
        withes: dict[str, str] = {}
        unit_labels = []
        over_order = "OVER (ORDER BY t.token_id)"
        first_token_segment = ""
        # Go through each unit member
        for n, m in enumerate(members):
            unit = m["unit"]
            label = unit.get("label", f"unit_{n}")
            unit_labels.append(label)
            # set ngram_table and over_order
            if n == 0:
                token_ref = sql_corpus.layer(label, self.token, pointer=True)
                ngram_table = next(t for t in token_ref.joins)
                over_order = f"OVER (ORDER BY {token_ref})"
            token_segment_lab = sql_str("{}", f"{label}_{self.segment.lower()}_id")
            token_segment = sql_corpus.layer(label, self.segment, pointer=True)
            first_token_segment = first_token_segment or token_segment.ref
            added_attributes = {}
            constraints = unit.get("constraints", [])
            for c in constraints:
                # constrained_n_gram ensures that each constraint is a simple comparison
                comparison = c["comparison"]
                left = comparison["left"]
                right = comparison["right"]
                left_is_ref = any(x in left for x in ("reference", "attribute"))
                ref = left if left_is_ref else right
                aname = ref.get("reference")
                if "attribute" in ref:
                    aname = ref.get("attribute").removeprefix(f"{label}.")
                added_attributes[aname] = 1
                ref_pointer = sql_corpus.attribute(
                    label, self.token, aname, pointer=True
                )
                ng_ref = sql_str("{}.{}", "ng", ref_pointer.alias)

                cst = cast(
                    Constraints,
                    _get_constraints(
                        cast(JSONObject, [c]),
                        self.token,
                        label,
                        *cst_args,
                        **{**cst_kwargs, "top_level": False},
                    ),
                )
                cst.make()
                conditions = cst.conditions()
                joins = cst.joins()
                lookup_tables = list(joins.items())

                # First unit: select ngram from it
                if n == 0:
                    ngram_selects.append(
                        ref_pointer.ref + sql_str(" AS {}", ref_pointer.alias)
                    )
                    token_pointer = str(
                        sql_corpus.layer(label, self.token, pointer=True)
                    )
                    over_order = f"OVER (ORDER BY {token_pointer})"
                # Next units: use LEAD
                else:
                    lead_ref = ref_pointer.ref.replace(
                        sql_str("{}.", label), sql_str("{}.", unit_labels[0])
                    )
                    ngram_selects.append(
                        f"LEAD({lead_ref}, {n}) {over_order} AS "
                        + sql_str("{}", ref_pointer.alias)
                    )
                    main_wheres[f"{token_segment} = {first_token_segment}"] = 1

                # Replace any occurrence of lab.attr with ng.lab_attr
                main_replaces[ref_pointer.ref] = ng_ref

                # no lookup: just use the conditions as they are
                if len(lookup_tables) < 2:
                    main_wheres[conditions] = 1
                # lookup: create a CTE
                else:
                    attr_map = self.config["mapping"]["layer"][self.token]["attributes"].get(aname) or {}  # type: ignore
                    att_key = cast(dict, attr_map).get("key") or aname
                    att_tab = (
                        cast(dict, attr_map).get("name")
                        or f"{self.token.lower()}_{aname.lower()}"
                    )
                    withes[sql_str("{}", ref_pointer.alias)] = (
                        sql_str(
                            "SELECT {}, {} FROM {}.{} {} WHERE ",
                            att_key,
                            att_key + "_id",
                            self.schema,
                            att_tab,
                            ref_pointer.alias,
                        )
                        + conditions
                    )
                    join_conds = set().union(*[j for j in joins.values() if isinstance(j, set)])  # type: ignore
                    for c in join_conds:
                        main_wheres[c] = 1
            # Select current token's segment_id
            if n == 0:
                ngram_selects.append(token_segment.ref + " AS " + token_segment_lab)
            else:
                ngram_selects.append(
                    f"LEAD({first_token_segment}, {n}) {over_order} AS {token_segment_lab}"
                )
            # Replace any occurrence of lab.segment_id with ng.lab_segment_id
            main_replaces[token_segment.ref] = sql_str("{}.", "ng") + token_segment_lab

            # now add any current token's attribute in groups
            for g in cast(list[SQLRef], groups):
                if g.entity != label:
                    continue
                quoted_alias = sql_str(" {}", g.alias)
                if any(s.endswith(quoted_alias) for s in ngram_selects):
                    continue
                g_ng_ref = sql_str("{}.{}", "ng", g.alias)
                ref_template = (
                    "{ref}" if n == 0 else f"LEAD({{ref}}, {n}) {over_order}"
                ) + f" AS {quoted_alias}"
                # lookup
                if len(g.joins) > 1:
                    p = g.pointer
                    if n > 0:
                        # replace t2. with t1. in LEAD(...)
                        to_replace = sql_str("{}.", g.entity)
                        replace_with = sql_str("{}.", unit_labels[0])
                        p = g.pointer.replace(to_replace, replace_with)
                    ngram_selects.append(ref_template.format(ref=p))
                    main_replaces[g.pointer] = g_ng_ref
                # non-lookup
                else:
                    ngram_selects.append(ref_template.format(ref=g.ref))
                    main_replaces[g.ref] = g_ng_ref
        # Now build the ngram CTE
        vec_segment = sql_corpus.layer("vec", self.segment, pointer=True)
        batch_suffix = self.batch.removeprefix(self.token.lower())
        vec_table = sql_str(
            "{}.{} AS {}", self.schema, "fts_vector" + batch_suffix, "vec"
        )
        vec_vector = sql_str("{}.{}", "vec", "vector")
        prefilter = Prefilter([{"sequence": sequence}], self.conf, dict(), "")
        prefilter_conjuncts = prefilter._prefilter_conjuncts()
        if all(p == "(!1a|1a)" for p in prefilter_conjuncts):
            ngram_cte = f"""ngram AS (
                SELECT {', '.join(ngram_selects)}
                FROM {ngram_table}
            )"""
        else:
            prefilter_made = " <1> ".join(prefilter_conjuncts)
            ngram_cte = f"""ngram AS (
                SELECT {', '.join(ngram_selects)}
                FROM {ngram_table}
                CROSS JOIN {vec_table}
                WHERE {vec_vector} @@ E'{prefilter_made}'
                AND {vec_segment} = {first_token_segment}
            )"""
        # sequence's part of
        seq_part_of = cast(dict, sequence).get("partOf") or []
        for po in seq_part_of:
            k, v = next(x for x in po.items())
            container_layer = cast(str, self.r.label_layer[v][0])
            if container_layer == self.segment:
                # simple t.segment_id = s.segment_id
                segment_segment = sql_corpus.layer(v, self.segment, pointer=True)
                wheres[f"{first_token_segment} = {segment_segment}"] = 1
                continue
            if _layer_contains(self.config, container_layer, self.token):
                # not explicitly anchored to segment: force use of segment's FK still
                anon_seg = self.r.unique_label(
                    "anonymous_segment", self.segment, self.r.label_layer
                )
                segment_sql = sql_corpus.layer(anon_seg, self.segment)
                segment_table = next(j for j in segment_sql.joins)
                # transfer partOf to segment
                unit_table[f"{segment_table}" + sql_str(" {}", segment_sql.alias)] = [k]
                wheres[f"{segment_sql.pointer} = {first_token_segment}"] = 1
                continue
            # weird part of (e.g. part of a named entity) > use anchor
            anc = cast(str, k).removeprefix("partOf").lower()
            container_ref = sql_corpus.anchor(v, container_layer, anc)
            contained_ref = sql_corpus.anchor(label, self.token, anc)
            wheres[f"{container_ref} && {contained_ref}"] = 1
        # All other part-of's
        for label, part_ofs in unit_table.values():
            if not part_ofs:
                continue
            for po in part_ofs:
                k, v = next(x for x in po.items())
                container_layer = cast(str, self.r.label_layer[v][0])
                contained_layer = cast(str, self.r.label_layer[label][0])
                if container_layer == self.segment and contained_layer == self.token:
                    token_segment = sql_corpus.layer(label, self.segment, pointer=True)
                    segment_segment = sql_corpus.layer(v, self.segment, pointer=True)
                    wheres[f"{token_segment} = {segment_segment}"] = 1
                    continue
                anc = cast(str, k).removeprefix("partOf").lower()
                container_ref = sql_corpus.anchor(v, container_layer, anc)
                contained_ref = sql_corpus.anchor(label, contained_layer, anc)
                wheres[f"{container_ref} && {contained_ref}"] = 1
        # all CROSS tables
        crosses = {w: 1 for w in withes}
        for t in [*unit_table, *tables]:
            if any(t.endswith(sql_str(" {}", x)) for x in unit_labels):
                continue
            if any(t.endswith(f" {x}") for x in withes):
                continue
            crosses[t] = 1
        # main WHERE
        wheres_replaced = {}
        for w in [*wheres, *main_wheres]:
            new_w = w
            for original, updated in main_replaces.items():
                new_w = new_w.replace(original, updated)
            wheres_replaced[new_w] = 1
        all_ctes = [f"{name} AS ({content})" for name, content in withes.items()]
        all_ctes.append(ngram_cte)
        main_query = f"""SELECT 1::int2 AS rstype,
        jsonb_build_array(FALSE, {', '.join(selects)})
        FROM ngram ng
        CROSS JOIN {' CROSS JOIN '.join(crosses)}
        WHERE {' AND '.join(wheres_replaced)}
        """
        group_by = []
        for g in groups:
            gref = g.ref
            for original, updated in main_replaces.items():
                gref = gref.replace(original, updated)
            group_by.append(gref)
        self.r.meta_json = {"result_sets": attribs}
        self.r.needed_results = """WITH {ctes},
            res1 AS (
                {query}
                GROUP BY {group}
            ),
            res0 AS (
                SELECT 0::int2 AS rstype,
                        jsonb_build_array(count(res1.*))
                FROM res1
            )
        """.format(
            ctes=",\n".join(all_ctes), query=main_query, group=", ".join(group_by)
        )

    def constrained_n_gram(self, plain_n_gram) -> bool:
        """
        Return whether a stats query contains a simple sequence of simple constrained tokens
        Each unit in the sequence must only have simple = or != conditions on one of its attributes
        """
        if plain_n_gram > 0:
            return False
        query = self.query_json["query"]
        sequences = [x for x in query if "sequence" in x]
        if not sequences or len(sequences) > 1:
            return False
        sequence: dict = cast(dict, sequences[0]["sequence"])
        members = cast(list[dict], sequence.get("members", []))
        for n, m in enumerate(members):
            unit: dict | None = m.get("unit")
            if not unit or unit.get("layer") != self.token:
                return False
            label = unit.get("label") or f"{self.token}_{n}"
            constraints: list[dict] = unit.get("constraints", [])
            for c in constraints:
                comparison: dict | None = c.get("comparison")
                if not comparison:
                    return False
                dummy_constraint = self.get_dummy_constraint(label, self.token)
                left = comparison.get("left") or {}
                right = comparison.get("right") or {}
                left_is_ref = any(x in left for x in ("reference", "attribute"))
                right_is_ref = any(x in right for x in ("reference", "attribute"))
                if not left_is_ref and not right_is_ref:
                    return False
                if left_is_ref and right_is_ref:
                    return False
                _, left_info = dummy_constraint.get_sql_expr(left, label)
                _, right_info = dummy_constraint.get_sql_expr(right, label)
                left_is_token = left_is_ref and left_info.get("layer") == self.token
                right_is_token = right_is_ref and right_info.get("layer") == self.token
                if not left_is_token and not right_is_token:
                    return False
        return True

    def simple_stats(
        self, results: QueryPart, attribs: list, plain_n_gram: int = 0
    ) -> None:
        """
        Generates a full SQL query for simple statistics,
        i.e. no reference to the match_list table
        """
        result = cast(dict, results[0])
        r = cast(JSONObject, result["resultsAnalysis"])
        funcs, groups, meta, filters_meta = self.analysis(
            1, result.get("label", "res1"), r
        )
        sql_query = """WITH res1 AS (
            SELECT 1::int2 AS rstype,
                    jsonb_build_array(FALSE, """
        selects: list[str] = []
        if groups:
            selects += [g.ref for g in groups]
        formats: dict[str, str] = {}
        for f in funcs:
            if plain_n_gram > 0:
                # If looking for a plain n-gram: count the number of tokens in each segment
                # minus 1 - the length of the n-gra
                content = sql_str(
                    "{}.content", "n gram"
                )  # label with a space: cannot be generated by user
                selects.append(
                    f"sum(greatest(0, jsonb_array_length({content}) - {plain_n_gram-1}))"
                )
                continue
            selects.append(f.select)
            formats = {a.alias: a.ref for a in f.anaphors}
            formats.update({g.alias: g.ref for g in groups})
        sql_query += ",".join(selects) + ")"  # Close jsonb_...
        # Common (keyword-)arguments for creating an SQL reference
        cst_args: tuple[Config, SQLCorpus] = (
            self.conf,
            self.r.sql,
        )
        cst_kwargs: dict[str, Any] = {
            "label_layer": self.r.label_layer,
            "entities": self.r.entities,
            "set_objects": self.r.set_objects,
            "n": self._n,
        }
        tables: dict[str, int | tuple[str, set]] = {}  # map tables to part of's
        wheres: dict[str, int] = {}
        is_constrained_n_gram = self.constrained_n_gram(plain_n_gram)
        unit_tables: dict[str, tuple[str, list[dict]]] = {}
        # List all the constraints from the main query
        for q in self.query_json["query"]:
            if "sequence" in q:
                if plain_n_gram == 0 or is_constrained_n_gram:
                    continue
                # If looking for a plain n-gram: count the number of tokens in each segment
                # minus 1 - the length of the n-gram > fastest is to use prepared_segment
                seq_lab = "n gram"  # label with a space: cannot be generated by user
                seq_table = sql_str(
                    "{}.{} {}", self.schema, f"prepared_{self.segment.lower()}", seq_lab
                )
                tables[seq_table] = 1
                seq = cast(dict, q["sequence"])
                seq_po = cast(list[dict], seq.get("partOf") or [])
                if seq_po:
                    seq_seg_lab = next(x for x in seq_po[0].values())
                    seg_layer = self.r.sql.layer(
                        seq_seg_lab, self.segment, pointer=True
                    )
                    seq_layer = self.r.sql.layer(seq_lab, self.segment, pointer=True)
                    seq_cond = f"{seg_layer} = {seq_layer}"
                    wheres[seq_cond] = 1
                continue
            is_main_constraint = "constraint" in q
            if not is_main_constraint and "unit" not in q:
                continue
            constraints: Constraints | None = None
            if is_main_constraint:
                obj = cast(JSONObject, [q["constraint"]])
                constraints = _get_constraints(
                    obj, "", "", *cst_args, top_level=True, **cst_kwargs
                )
                self._n = constraints._n + 1 if constraints else self._n
            u = cast(dict, q.get("unit") or {})
            lay = u.get("layer") or ""
            lab = u.get("label") or ""
            po = u.get("partOf") or []
            consts = u.get("constraints", [])
            if not is_main_constraint:
                # UNIT
                constraints = _get_constraints(
                    consts,
                    lay,
                    lab,
                    *cst_args,
                    # part_of=po, # handle part of separately
                    allow_any=True,
                    **cst_kwargs,
                )
            if not constraints:
                continue
            for t, ws in constraints.joins().items():
                tables[t] = 1
                if not ws:
                    continue
                wheres.update({w: 1 for w in cast(set, ws)})
            cond = constraints.conditions()
            if cond:
                wheres[cond] = 1
            if is_main_constraint:
                continue
            # reference the unit tables along with their part of's
            lay_ref = self.r.sql.layer(lab, lay)
            unit_tables[next(x for x in lay_ref.joins)] = (lab, po)
        # Now process the analysis functions
        for f in funcs:
            tables.update(f.tables)
            wheres.update(f.wheres)
            tables.update({j: 1 for a in f.anaphors for j in a.joins})
            wheres.update(
                {
                    w: 1
                    for a in f.anaphors
                    for ws in a.joins.values()
                    for w in ws
                    if w.strip()
                }
            )
            tables.update({j: 1 for g in f.groups for j in g.joins})
            wheres.update(
                {
                    w: 1
                    for g in f.groups
                    for ws in g.joins.values()
                    for w in ws
                    if w.strip()
                }
            )
        # Sort the unit tables by inclusion relation
        ut_sorter = lambda x, y: (
            -1
            if any(
                # if unit's label == any of the partOf* values
                unit_tables[x][0] == next(p for p in po.values())
                for po in unit_tables[y][1]
            )
            else 1
        )
        sorted_ut = sorted(unit_tables, key=cmp_to_key(ut_sorter))
        if is_constrained_n_gram:
            self.make_constrained_n_gram(
                selects,
                unit_tables,
                attribs,
                tables,
                wheres,
                groups,
                cst_args,
                cst_kwargs,
            )
            return
        from_table = ""
        # write the part-of and conditions of the unit constraints
        for unit_table in sorted_ut:
            lab, part_ofs = unit_tables[unit_table]
            lay = (self.r.label_layer.get(lab) or ("", ""))[0]
            part_of_conds: list[str] = []
            in_segment = False
            for po in part_ofs:
                part_anchor, parent = next(x for x in po.items())
                anchor = part_anchor.removeprefix("partOf").lower()
                parent_layer = (self.r.label_layer.get(parent) or ("", ""))[0]
                in_segment = parent_layer == self.segment
                if in_segment and lay == self.token:
                    # special case: replace anchor-based conditions with seg_id for tok-seg
                    tok_seg_id = self.r.sql.layer(lab, self.segment, pointer=True)
                    seg_seg_id = self.r.sql.layer(parent, self.segment, pointer=True)
                    tok_seg_cond = f"{tok_seg_id} = {seg_seg_id}"
                    if tok_seg_cond not in part_of_conds:
                        part_of_conds.append(tok_seg_cond)
                    continue
                parent_anc = self.r.sql.anchor(parent, parent_layer, anchor)
                child_anc = self.r.sql.anchor(lab, lay, anchor)
                part_of_conds.append(f"{parent_anc} && {child_anc}")
            # First write the main FROM table
            if not from_table:
                from_table = unit_table
                sql_query += "\nFROM " + unit_table
                for poc in part_of_conds:
                    wheres[poc] = 1
                continue
            # Unclean heuristic to catch unit-specific conditions
            unit_specficic_conds = [
                c
                for c in wheres
                if all(x == lab for x in re.findall(r"""\"([^"]+)\"\.""", c))
            ]
            for c in unit_specficic_conds:
                wheres.pop(c, "")
            ands = " AND ".join([*part_of_conds, *unit_specficic_conds])
            # Token-in-segment: JOIN ON (t.seg_id = s.seg_id)
            if lay == self.token and in_segment:
                sql_query += f"\nJOIN {unit_table} ON ({ands})"
                continue
            # Any other unit: CROSS JOIN LATERAL
            sql_query += f"\nCROSS JOIN LATERAL (SELECT * FROM {unit_table}"
            if ands:
                sql_query += f" WHERE {ands}"
            sql_query += sql_str(") {}", lab)
        # join all the tables
        for t in tables:
            if t in unit_tables:
                continue
            sql_query += "\nCROSS JOIN " + t
        if wheres:
            sql_query += "\nWHERE "
        for w in wheres:
            if not w.strip():
                continue
            sql_query += f"({w}) AND "
        if wheres:
            sql_query = sql_query.removesuffix(" AND ")
        if groups:
            sql_query += f"\nGROUP BY ({','.join(g.ref for g in groups)})"
        # TODO: change this for a sum when frequency is in functions?
        sql_query += """
        ),
        res0 AS (
            SELECT 0::int2 AS rstype,
                    jsonb_build_array(count(res1.*))
            FROM res1
        )"""
        self.r.meta_json = {"result_sets": attribs}
        self.r.needed_results = sql_query.format(**formats)

    def results(self) -> tuple[QueryJSON, QueryData]:
        """
        Build the results section of the postgres query
        """
        strings = []
        attribs = []

        made: str
        meta: ResultMetadata

        self.add_query_entities(self.query_json)
        self.add_set_objects(self.query_json)

        results = self.query_json.get("results")
        if not results:
            raise ValueError("Results needed in JSON")

        ngram_plain_len = (
            0  # 0 if not looking for a plain n-gram, otherwise length of n-gram
        )

        # Check that all entity references are legit
        legal_refs = set("*")
        for obj in self.query_json.get("query", []):
            if "unit" in obj:
                if "quantor" in cast(dict, obj["unit"]):
                    self.r.is_simple_stats = False
                legal_refs.add(cast(dict, obj["unit"]).get("label", ""))
            elif "sequence" in obj:
                sequence: dict[str, Any] = cast(dict[str, Any], obj["sequence"])
                rep = _parse_repetition(sequence.get("repetition", "1"))
                if rep != (1, 1):
                    self.r.is_simple_stats = False
                    continue
                legal_refs.add(sequence.get("label", ""))
                members = sequence.get("members", [])
                for m in members:
                    if "unit" in m:
                        legal_refs.add(m["unit"].get("label", ""))
                        if not m["unit"].get("constraints"):
                            ngram_plain_len += 1
                        else:
                            # self.r.is_simple_stats = False
                            ngram_plain_len = 0
                    else:
                        self.r.is_simple_stats = False
                        ngram_plain_len = 0
            elif "set" in obj:
                self.r.is_simple_stats = False
                legal_refs.add(cast(dict, obj["set"]).get("label", ""))
                continue

        for result in results:
            if "resultsPlain" in cast(JSONObject, result):
                layers_conf = cast(dict, self.config["layer"])
                first_class = cast(dict, self.config["firstClass"])
                legal_layers_plain_entities = {
                    x.lower()
                    for x, y in layers_conf.items()
                    if x in (first_class["token"], first_class["segment"])
                    or y.get("contains") == first_class["token"]
                }
                plain = cast(JSONObject, result["resultsPlain"])
                ents = cast(list[str], plain["entities"])
                for e in ents:
                    assert e in legal_refs, ReferenceError(
                        f"Label {e} cannot be referenced (is not declared or scope-bound)"
                    )
                    ll = self.r.label_layer.get(e, ("", {}))
                    assert (
                        e == "*"
                        or ll[0].lower() in legal_layers_plain_entities
                        or "members" in ll[1]
                    ), ReferenceError(
                        f"Invalid entity reference '{e}': only {' and '.join(legal_layers_plain_entities)} entities are currently supported as entities of plain results."
                    )
                    self.r.entities.add(e)
                    lay, met = self.r.label_layer.get(e, (None, None))
                    if lay is None and met is None:
                        continue
                    for mem in cast(list, cast(JSONObject, met).get("members", [])):
                        if "label" in mem:
                            self.r.entities.add(mem["label"])

            elif "resultsCollocation" in cast(JSONObject, result):
                coll = cast(JSONObject, result["resultsCollocation"])
                if c := coll.get("center"):
                    assert c in legal_refs, ReferenceError(
                        f"Label {c} cannot be referenced (is not declared or scope-bound)"
                    )
                    self.r.entities.add(cast(str, c).lower())

        kind: str
        r: JSON

        n_analyses = 0

        for i, result in enumerate(results, start=1):
            kind, _r = next((x for x in list(result.items()) if x[0] != "label"), {})
            r = cast(JSONObject, _r)
            # varname = cast(str, r.get("label", f"untitled_{i}"))
            varname = cast(str, result.get("label", f"untitled_{i}"))
            if kind == "resultsPlain":
                self.r.is_simple_stats = False
                context = cast(
                    str,
                    next((x for x in cast(list[str], r.get("context", ["s"]))), "s"),
                )  # list in case of parallel corpus
                # todo: handle 1+ contexts in case of parallel corpus queries
                enti = cast(list[str], r.get("entities", []))
                made, meta = self._kwic(i, varname, context, enti)
            elif kind == "resultsAnalysis":
                n_analyses += 1
                funcs, groups, meta, filters_meta = self.analysis(i, varname, r)
                assert all(
                    any(g.alias == g2.alias for f in funcs for g2 in f.groups)
                    for g in groups
                ), AssertionError(
                    "The analysis functions cannot make use of all the attributes"
                )
                # Select the groups from match_list
                for g in groups:
                    self.r.selects.add(g.ref + sql_str(" AS {}", g.alias))
                # Select the required anaphors from match_list
                for f in funcs:
                    for a in f.anaphors:
                        self.r.selects.add(a.ref + sql_str(" AS {}", a.alias))
                ctes = self.make_analysis_ctes(i, groups, funcs)
                if len(ctes) > 2:
                    # 2 CTEs = only one is doing the analysis job, so still simple
                    # 2+: can't do it in a single resN
                    self.r.is_simple_stats = False
                made = "\n,".join(ctes)
                if filters_meta:
                    self.r.post_processes[i] = filters_meta
            elif kind == "resultsCollocation":
                self.r.is_simple_stats = False
                self._add_collocation_selects(r)
                made, meta = self.collocation(i, varname, r)

            strings.append(made)
            attribs.append(meta)

        self.r.is_simple_stats = self.r.is_simple_stats and n_analyses < 2
        if self.r.is_simple_stats:
            self.simple_stats(results, attribs, ngram_plain_len)
            return self.query_json, self.r

        strings.append(COUNTER)
        self.r.meta_json = {"result_sets": attribs}
        self.r.needed_results = "\n , ".join(strings)

        return self.query_json, self.r

    def _add_collocation_selects(self, result: dict) -> None:
        """
        For collocation query with space, we add the 'space' obj to entities
        so its criteria end up in match_list.

        We do this even when the space object is a set object and otherwise
        not in entities. This might change ... if space is a set, maybe the
        criteria go into the collocation CTE instead of match_list CTE
        """
        # TODO: support a list of references as "space"
        # space = result.get("space", [])
        sql: SQLCorpus = self.r.sql
        space = result.get("space", "")
        center = result.get("center", "")
        feat = cast(str, result.get("attribute", {}).get("reference", "lemma"))

        alias = space or center
        if space:
            if space in self.r.set_objects:
                formed = process_set(
                    self.conf,
                    self.r,
                    self._n,
                    self.token,
                    self.segment,
                    self._underlang,
                    self.find_set(space) or {},
                    seg_label="___seglabel___",
                    attribute=feat,
                    label=f"{space}_{feat}",
                )
            else:
                # TODO: must be the label of a unit that contains tokens or of a sequence
                pass
        else:
            if center in self.r.set_objects:
                raise ValueError(f"center cannot be set ({center})")
            # Only add if center is a token ref (could be a sequence ref)
            elif self.r.label_layer.get(center, ("", None))[0] == self.token:
                center_ref = sql.layer(center, self.token, pointer=True)
                alias = center_ref.alias
                formed = sql_str(f"{center_ref} AS {LR}", alias)
                self.r.selects.add(formed)
                self.r.entities.add(alias)
            return None

        self.r.selects.add(formed)
        # add entity: thead_lemma_id
        self.r.entities.add(alias)

    def _update_context(self, context: str) -> None:
        """
        Add kwic context joins, selects, needed objects
        """
        lay: str
        lay, _ = self.r.label_layer[context]
        first_class: dict[str, str] = cast(dict[str, str], self.config["firstClass"])
        tok = first_class["token"]
        # keys = {first_class[f].lower() for f in {"segment", "document"}}
        # keys = set({first_class["segment"].lower()})
        keys = {
            x
            for x in cast(dict, self.config["layer"])
            if _layer_contains(self.config, x, tok) and x != tok
        }
        err = (
            f"Context not allowed: {lay.lower()} not in {' or '.join(k for k in keys)}"
        )
        assert lay in keys, err
        context_ref = self.r.sql.layer(context, lay, pointer=True)
        select = sql_str(f"{context_ref} AS {LR}", context_ref.alias)
        self.r.selects.add(select)
        self.r.entities.add(context_ref.alias)
        return None

    def _process_entity(self, ent: str) -> tuple[list[str], list[Details]]:
        """
        Add kwic metadata and update entities list with requested kwic item
        """
        entities_involved: list[str] = []
        attribs: list[Details] = []
        lay: str
        rest: dict[str, Any]
        lay, rest = self.r.label_layer[ent]

        # sets are simple: just return their name
        if rest.get("_is_set"):
            entities_involved.append(ent)
            attribs.append({"name": ent, "type": "set", "multiple": True})
            return entities_involved, attribs

        # the user might have passed a sequence ...
        members = cast(list, rest.get("members", []))
        # if it is not a sequence or a set:
        if "members" not in rest:
            entities_involved.append(ent)
            mult = False
            typ = self.r.label_layer[ent][0]
            attribs.append({"name": ent, "type": typ, "multiple": mult})
            return entities_involved, attribs

        details: Details = {
            "name": ent,
            "type": "sequence",
            "multiple": True,
            "members": [],
        }

        if rest.get("_is_group"):
            details["type"] = "group"

        for i, mem in enumerate(members):
            if "unit" not in mem:
                continue
            label = cast(str, mem["unit"].get("label", ""))
            if not label:
                # If the token has no label then we don't need to fetch it?
                continue
                # label = f"anonymous_token_from_{ent}_{str(i)}".lower()
                # lay = self.token
            else:
                lay, _ = self.r.label_layer[label]
            if lay == self.token:
                if label not in self.r.set_objects:
                    ent_ref = self.r.sql.layer(label, lay, pointer=True)
                    formed = sql_str(f"{ent_ref} AS {LR}", ent_ref.alias)
                    self.r.selects.add(formed)
                    if label not in self.r.entities:
                        self.r.entities.add(label)
                piece: Details = {"name": label, "type": lay, "multiple": False}
                cast(list, details["members"]).append(piece)
            entities_involved.append(label)

        if all(entities_involved):
            return entities_involved, [details]

        entities_involved = [ent]
        attribs = [{"name": ent, "type": "Token", "multiple": False}]

        return entities_involved, attribs

    def make_analysis_ctes(
        self,
        i: int,
        groups: list[SQLRef],
        funcs: list[AnalysisFunction],
        from_table: str = "match_list",
    ) -> list[str]:
        groups_alias_to_code: dict[str, str] = {
            g.alias: f"g{n}" for n, g in enumerate(groups)
        }
        ungrouped_funcs: dict[str, list[AnalysisFunction]] = {}
        funcs_by_groups: dict[str, list[AnalysisFunction]] = {}
        f_names = []
        for f in funcs:
            f_names.append(f.name)
            for subf in f.nested_fns:
                if not subf.force_own_cte:
                    continue
                ungrouped_funcs[subf.name] = [subf]
            if f.force_own_cte:
                ungrouped_funcs[f.name] = [f]
                continue
            fgs_key = "_".join(
                f"g{n}"
                for n, g in enumerate(groups)
                if any(g.alias == g2.alias for g2 in f.groups)
            )
            funcs_by_groups[fgs_key] = [*funcs_by_groups.get(fgs_key, []), f]
        main_fn_selects: list[tuple[str,str]] = []
        ctes: list[str] = []
        for gg, fs in {**ungrouped_funcs, **funcs_by_groups}.items():
            cte = f"res{i}_{gg} AS ("
            fgs = fs[0].groups
            own_from = not fgs or len(fs) == 1 and fs[0].force_own_cte
            select_groups = [
                g.ref + sql_str(" AS {}", groups_alias_to_code[g.alias])
                if own_from
                else sql_str(
                    "{}.{} AS {}",
                    from_table,
                    g.alias,
                    groups_alias_to_code[g.alias]
                )
                for g in fgs
            ]
            select_funcs = [f"{f.select} AS v{n}" for n, f in enumerate(fs)]
            # Add selects to main only if f is in funcs (i.e. not just nested)
            main_fn_selects += [
                (f.name, f"res{i}_{gg}.v{n}")
                for n, f in enumerate(fs)
                if f.name in f_names
            ]
            cte += f"\n    SELECT {', '.join([*select_groups, *select_funcs])}"
            if not own_from:
                cte += sql_str("\nFROM {}", from_table)
            joins: dict[str, int] = {}
            wheres: dict[str, int] = {}
            for f in fs:
                joins.update(f.tables)
                wheres.update({w.strip(): 1 for w in f.wheres if w.strip()})
            if joins:
                if own_from:
                    first_j = next(j for j in joins)
                    joins.pop(first_j)
                    cte += "\nFROM " + first_j
                # we might have removed the only join table
                if joins:
                    cte += "\nCROSS JOIN " + " CROSS JOIN ".join(joins)
            elif not fgs:
                cte += sql_str("\nFROM {}", from_table)
            if wheres:
                cte += "\nWHERE " + " AND ".join(wheres)
            groups_str = ", ".join(
                g.ref if own_from else sql_str("{}.{}", from_table, g.alias) for g in fgs
            )
            if groups_str:
                fg_aliases = {fg.alias for fg in fgs}
                # Handle any nested function
                for f in fs:
                    if f not in funcs:
                        continue
                    for nf in f.nested_fns:
                        if not nf.force_own_cte:
                            continue
                        nf_table = f"res{nf.i}_{nf.name}"
                        if not nf.groups:
                            # add a dummy group by for nested fns without grouping
                            groups_str += ", " + sql_str("{}.{}", nf_table, "v0")
                            continue
                        # add a conditions for all relevant groups
                        nfg_cond = " AND " if wheres else "\nWHERE "
                        cte += (
                            nfg_cond +
                            " AND ".join(
                                sql_str(
                                    f"{nf_table}.{{}} = {from_table}.{{}}",
                                    groups_alias_to_code[nfg.alias],
                                    nfg.alias
                                )
                                for nfg in nf.groups
                                if nfg.alias in fg_aliases
                            )
                        )
                cte += f"\n GROUP BY ({groups_str})"
            cte += "\n)"
            cte_format_kwargs = {a.alias: a.alias for f in fs for a in f.anaphors}
            cte_format_kwargs.update({g.alias: g.alias for g in fgs})
            ctes.append(cte.format(**cte_format_kwargs))
        funcs_for_largest = {
            x: fs
            for x, fs in funcs_by_groups.items()
            if all(not f.force_own_cte for f in fs)
        }
        largest_group = sorted(
            funcs_for_largest, key=lambda x: len(funcs_for_largest[x]), reverse=True
        )[0]
        assert all(
            any(g.alias == g2.alias for g2 in funcs_by_groups[largest_group][0].groups)
            for g in groups
        ), AssertionError(
            "The analysis functions could not make use of all the provided attributes"
        )
        largest_group_cte = f"res{i}_{largest_group}"
        main_cte = f"res{i} AS ("
        main_cte += f"\nSELECT {i}::int2 AS rstype, jsonb_build_array(FALSE, "
        main_cte += ", ".join(
            sql_str("{}.{}", largest_group_cte, groups_alias_to_code[g.alias])
            for g in groups
        )
        main_cte += ", "  # between groups and funcs
        sorted_main_fn_selects = sorted(
            main_fn_selects,
            key=lambda x: next(n for n, y in enumerate(funcs) if y.name == x[0])
        )
        main_cte += ", ".join(s for _, s in sorted_main_fn_selects)
        main_cte += ")"  # close jsonb_build_array
        main_cte += sql_str("\nFROM {}", largest_group_cte)
        for gg, fs in {**funcs_by_groups, **ungrouped_funcs}.items():
            if not any(f.name in f_names for f in fs):
                continue
            fgs = fs[0].groups
            cte_name = sql_str("{}", f"res{i}_{gg}")
            # No need to join the largest group's CTE: it's already "FROM"
            if gg == largest_group:
                continue
            if not fgs:
                # TODO: HANDLE THIS, THERE MAY BE MULTIPLE TOTALs
                main_cte += f"\nCROSS JOIN {cte_name}"
            else:
                main_cte += f"\nJOIN {cte_name} ON ("
                main_cte += " AND ".join(
                    sql_str(
                        "{}.{} = "+cte_name+".{}",
                        largest_group_cte,
                        groups_alias_to_code[g.alias],
                        groups_alias_to_code[g.alias],
                    )
                    for g in fgs
                )
                main_cte += ")"
        main_cte += "\n)"
        ctes.append(main_cte)
        return ctes

    def get_dummy_constraint(self, label: str, layer: str):
        return Constraint(
            {},
            "",
            {},
            label,
            layer,
            self.conf,
            "",
            self.r.label_layer,
            self.r.entities,
        )

    def parse_attribute(self, att: dict[str, str]) -> tuple[str, RefInfo, SQLRef]:
        alab = att["attribute"].split(".")[0]
        alay = (self.r.label_layer.get(alab) or ("", ""))[0]
        dummy_constraint = self.get_dummy_constraint(alab, alay)
        ref, ref_info = dummy_constraint.get_sql_expr(att)
        sql_ref: SQLRef = ref_info.get("sql") or SQLRef(
            alab, att["attribute"], alab, att["attribute"], {}
        )
        if ref != sql_ref.ref and ref.startswith(sql_ref.ref):
            # complex attribute (probably global attribute)
            sql_ref.ref = ref
            sql_ref.alias = att["attribute"].replace(".", "_")
        # ref, ref_info, sql_ref
        return ref, ref_info, sql_ref

    def analysis(
        self, i: int, label: str, result: JSONObject
    ) -> tuple[list[AnalysisFunction], list[SQLRef], ResultMetadata, list[dict]]:
        """
        Return a list of AnalysisFunction for each row under 'functions' in result,
        a list of SQLRef's for the attribute groups and ResultMetadata
        """
        meta_attribs = []
        attributes = cast(list[str | dict], result.get("attributes") or [])
        functions = cast(list[str | dict], result["functions"])
        groups: list[SQLRef] = []
        for a in attributes:
            assert "attribute" in a, AssertionError(
                f"All the attributes of an analysis result must be references to entity attributes (invalid {a})"
            )
            aref = cast(dict[str, str], a).get("attribute") or ""
            alab, aname = aref.split(".", maxsplit=1)
            assert "." in aref, AssertionError(
                f"All the attributes of an analysis result must be references to entity attributes (invalid {aref})"
            )
            _, _, asql = self.parse_attribute(cast(dict, a))
            groups.append(asql)
            meta_attribs.append(
                {"name": f"{alab}_{aname.replace('.','_')}", "type": aref}
            )
        sorter = lambda x, y: (
            1 if _layer_contains(cast(dict, self.config), x, y) else -1
        )
        lowest_layer = next(
            x
            for x in sorted(
                set(l[0] for l in self.r.label_layer.values()), key=cmp_to_key(sorter)
            )
        )
        n_lowest_layer = len(
            {
                r
                for r in self.r.all_refs
                if self.r.label_layer.get(r, ("", ""))[0] == lowest_layer
            }
        )
        funcs: list[AnalysisFunction] = []
        for f in functions:
            if f == "frequency":
                func = AnalysisFunction(
                    i, self, {"functionName": "frequency", "arguments": []}, groups
                )
                funcs.append(func)
            if not isinstance(f, dict):
                continue
            # If counting the lowest layer and there is only one entity of the lowest layer in the query,
            # counting it is practically equivalent to frequency
            if f.get("functionName") == "count":
                count_arg: dict = (f.get("arguments") or [{}])[0]
                count_arg_lab = count_arg.get("entity") or ""
                count_arg_lay = (self.r.label_layer.get(count_arg_lab) or ("", ""))[0]
                if count_arg_lay == lowest_layer and n_lowest_layer == 1 and len(functions) == 1:
                    func = AnalysisFunction(
                        i, self, {"functionName": "frequency", "arguments": []}, groups
                    )
                    funcs.append(func)
                    continue
            # Complex parse
            self.r.is_simple_stats = False
            func = AnalysisFunction(i, self, f, groups)
            funcs.append(func)
        group_attribs = [{"name": g.alias, "type": g.ref} for g in groups]
        func_attribs = [{"name": f.name, "type": f.type} for f in funcs]
        meta: ResultMetadata = {
            "attributes": group_attribs + func_attribs,
            "name": label,
            "type": "analysis",
        }
        filters = cast(JSONObject, result.get("filter") or [])
        _, filters_meta = self._process_filters(filters)
        return funcs, groups, meta, filters_meta

    def _kwic(
        self,
        i: int,
        label: str,
        context: str,
        ents: list[str],
    ) -> tuple[str, ResultMetadata]:
        """
        Produce a KWIC query and its JSON metadata
        """
        entout: list[str] = []
        select_extra = ""

        doc_join = ""

        self._update_context(context)
        context_layer = self.r.label_layer[context][0]

        lay: str
        tokens: list[dict] = []

        include_disjunction: bool = False
        if "*" in ents:
            new_ents = [e for e in ents if e != "*"]
            ents = new_ents
            # Tokens in sequences
            for lab, (lay, obj) in cast(dict, self.r.label_layer).items():
                if lay != self.token:
                    continue
                part_of: list[dict[str, str]] = cast(
                    list[dict[str, str]], obj.get("partOf", [])
                )
                if context not in [next(x for x in p.values()) for p in part_of]:
                    continue
                if _bound_label(lab, self.query_json):
                    continue
                is_fixed_token_in_sequence: bool = any(
                    lab in (m.label, m.internal_label)
                    for seq in self.r.sqlsequences
                    for m in seq.get_members()
                )
                if not is_fixed_token_in_sequence:
                    continue
                ents.append(lab)
            # Main tokens
            for u in self.query_json["query"]:
                if not isinstance(u, dict):
                    continue
                if "constraint" in u:
                    constraint = cast(dict, u["constraint"])
                    is_or = (
                        constraint.get("logicalExpression", {}).get("naryOperator")
                        == "OR"
                    )
                    include_disjunction = include_disjunction or (
                        is_or
                        and any(
                            "unit" in x or "sequence" in x and "quantor" not in x
                            for x in cast(
                                list,
                                constraint["logicalExpression"]["args"],
                            )
                        )
                    )
                if "unit" not in u:
                    continue
                part_of = cast(
                    list[dict[str, str]], cast(dict, u["unit"]).get("partOf", [])
                )
                if context not in [next(x for x in p.values()) for p in part_of]:
                    continue
                lab = cast(dict, u["unit"]).get("label")
                if not lab:
                    continue
                ents.append(cast(str, lab))

        for e in ents:
            lay, meta = self.r.label_layer[e]
            # todo: if group, add ARRAY[]
            if e in self.r.set_objects:
                select = process_set(
                    self.conf,
                    self.r,
                    self._n,
                    self.token,
                    self.segment,
                    self._underlang,
                    self.find_set(e) or {},
                    seg_label="___seglabel___",
                    attribute="___tokenid___",
                    label=e,
                )
                # cannot be lowercased because it is a subquery and may have WHERE
                self.r.selects.add(select)
                self.r.entities.add(e)
                continue

            if lay == self.token:
                is_fixed_token_in_sequence = any(
                    m.label == e
                    for seq in self.r.sqlsequences
                    for m in seq.get_members()
                )
                if is_fixed_token_in_sequence or e in self.r.set_objects:
                    continue
                ent_ref = self.r.sql.layer(e, lay, pointer=True)
                select = sql_str(f"{ent_ref} AS {LR}", ent_ref.alias)
                self.r.selects.add(select)
                self.r.entities.add(ent_ref.alias)

        for e in ents:
            entities_list, attributes = self._process_entity(e)
            conf_layer_info: dict[str, Any] = cast(
                dict[str, Any], self.conf_layer.get(lay, {})
            )
            if (
                isinstance(attributes, list)
                and isinstance(attributes[0], dict)
                and attributes[0].get("type", "") in ("group", "sequence")
            ):
                entout += [cast(dict, attributes[0]).get("name", "")]
                # entout += [f"ARRAY[{', '.join(entities_list)}]"]
            elif conf_layer_info.get("contains", "").lower() == self.token.lower():
                container_lab = self.r.unique_label(
                    f"{e}_container", "_internal", self.r.sql.used_aliases
                )
                cont_tok_ref = self.r.sql.layer(
                    "contained_token", self.token, pointer=True
                )
                cont_tok_stream_ref = self.r.sql.anchor(
                    "contained_token", self.token, "stream"
                )
                ent_lay, _ = self.r.label_layer[e]
                ent_stream_ref = self.r.sql.anchor(e, ent_lay, "stream")
                cont_tok_tab: str = next(x for x in cont_tok_ref.joins)
                select = sql_str(
                    f"""(SELECT array_agg({cont_tok_ref})
FROM {cont_tok_tab}
WHERE {ent_stream_ref} && {cont_tok_stream_ref}
) AS {LR}""",
                    container_lab,
                )
                self.r.selects.add(select)
                self.r.entities.add(container_lab)
                entout += [container_lab]
            else:
                entout += entities_list
            tokens += attributes

        quoted_entouts = [sql_str("{}", x) for x in entout]
        self.r.selects = self.r.selects.union({x for x in quoted_entouts})
        ents_form: str = ", ".join(quoted_entouts)
        doc_join = ""
        extras: list[str] = []
        ranges: list[dict[str, Any]] = []

        for anchor in ("time", "stream"):
            if _is_anchored(self.config, context_layer, anchor):
                out_ref = self.r.sql.anchor(context, context_layer, anchor)
                self.r.selects.add(sql_str(f"{out_ref} AS {LR}", out_ref.alias))
                self.r.entities.add(out_ref.alias)
                fr = sql_str(
                    "array[lower(match_list.{}), upper(match_list.{})]",
                    out_ref.alias,
                    out_ref.alias,
                )
                self.r.selects.add(sql_str("{}", out_ref.alias))
                extras.append(fr)
                ranges.append(
                    {
                        "name": out_ref.alias,
                        "type": "list[int]",
                        "multiple": True,
                        "range_name": (
                            "frame_ranges" if anchor == "time" else "char_ranges"
                        ),
                    }
                )

        if extras:
            formed = ", ".join(extras)
            select_extra = ", " + formed

        attribs = self._make_attribs(context, context_layer, tokens, ranges)

        if include_disjunction:
            ents_form = (
                "disjunction_matches"
                if not ents_form
                else f"{ents_form}, disjunction_matches"
            )
            self.r.selects.add(sql_str("{}", "disjunction_matches"))
            attribs[1]["data"].append(
                {"name": "disjunction_matches", "type": "set", "multiple": True}
            )

        # TODO: pick t.segment_id (add to r.selects) from one of the tokens if context is not seg
        context_ref = sql_str("{}", context)
        if context_layer != self.segment:
            first_token = next(
                (e for e in ents if self.r.label_layer[e][0] == self.token), None
            )
            assert first_token, ReferenceError(
                f"Contexts wider than {self.segment} require at least one {self.token} entity"
            )
            ft_seg_ref = self.r.sql.not_attribute(
                first_token, self.token, f"{self.segment.lower()}_id"
            )
            ft_select = sql_str(f"{ft_seg_ref} AS {LR}", ft_seg_ref.alias)
            self.r.selects.add(ft_select)
            self.r.entities.add(ft_seg_ref.alias)
            context_ref = sql_str("{}", ft_seg_ref.alias)

        out = f"""
            res{i} AS ( SELECT DISTINCT
            {i}::int2 AS rstype,
            jsonb_build_array({context_ref}, jsonb_build_array({ents_form}) {select_extra})
        FROM
            match_list
            {doc_join}
        )
        """
        metadata: ResultMetadata = {
            "attributes": attribs,
            "name": label,
            "type": "plain",
        }
        return out, metadata

    def _get_label_layer(self, name: str) -> None | tuple[str, str]:
        """
        Get a label/layer with layer matching name, or return None
        """
        return next(
            (
                (k, v)
                for k, (v, _) in self.r.label_layer.items()
                if v.lower() == name.lower()
            ),
            None,
        )

    def _make_attribs(
        self,
        context: str,
        context_layer: str,
        tokens: list[dict],
        ranges: list[dict],
    ) -> list[dict]:
        """
        Format kwic metadata for queries
        """

        out: list[dict] = [
            {
                "name": "identifier",
                "label": context,
                "layer": context_layer,
                "type": "str|int",
                "multiple": False,
            },
            {
                "name": "entities",
                "multiple": True,
                "data": tokens,
                "type": "list[dict]",
            },
        ]

        for r in ranges:
            range_name = r.pop("range_name", "ranges")
            out.append(
                {
                    "name": range_name,
                    "type": "list[dict]",
                    "multiple": True,
                    "data": r,
                }
            )

        return out

    def _process_filters(self, filt: JSONObject) -> tuple[str, list[dict[str, Any]]]:
        """
        Get a where string and metadata for stat filters
        """
        err = "non-simple comparison not supported here yet"
        if not filt:
            return "", []
        out: list[dict[str, Any]] = []
        wheres: set[str] = set()
        comps: list[dict] = cast(
            list[dict], [f.get("comparison") for f in cast(dict, filt)]
        )
        for comp in comps:
            left, comparator, _, right = _parse_comparison(comp)
            left_str = left.get("label") or left.get("reference")
            right_str = next(x for x in cast(dict, right).values())
            if not left_str or not right_str:
                continue
            if left_str in ("frequency", "rank"):
                out.append(
                    {
                        "comparison": {
                            "left": left_str,
                            "comparator": comparator,
                            "right": right_str,
                        }
                    }
                )
            else:
                wheres.add(" ".join([left_str, comparator, right_str]))
            # wheres.add(f"{entity} {operator.replace('=','~') if type == 'regexComparison' else operator} '{text}'")

        if wheres:
            strung = " WHERE " + " AND ".join(wheres)
        else:
            strung = ""
        return strung, out

    def _space_item(self, item: str) -> tuple[set[str], Joins]:
        """
        Unused method: when collocation space is not in self.r.entities,
        the joins/wheres do not happen in match_list and would need to
        happen in the collocation cte.

        Right now though, we add space to entities. If this changes,
        we use this data to format the joins and wheres inside the collation cte
        """
        if item.lower() in self.r.entities:
            return set(), {}

        wheres: set[str] = set()
        joins: Joins = {}
        lay: str
        rest: dict[str, Any]
        lay, rest = self.r.label_layer[item]
        cons: JSONObject = rest.get("constraints", {})

        if not cons:
            return wheres, joins

        constraints: Constraints | None = _get_constraints(
            cons,
            lay,
            item,
            self.conf,
            self.r.sql,
            n=self._n,
            label_layer=self.r.label_layer,
            entities=self.r.entities,
            part_of=cast(list[dict[str, str]], rest.get("partOf", [])),
            set_objects=self.r.set_objects,
            allow_any=True,
        )

        if constraints is not None:
            self._n = constraints._n + 1
            constraints.make()
            cond = constraints.conditions()
            if cond:
                wheres.add(cond)
            for k, v in constraints.joins().items():
                joins[k] = v

        return wheres, joins

    def _freq_n_table(self) -> str:
        """
        Get the total word count table (it has one column, freq)
        """
        batch: str = self.batch
        if batch.endswith("rest"):
            batch = batch[:-4]
        else:
            batch = batch.rstrip("0123456789")
        return batch + "_n"

    def _freq_table(self) -> str:
        """
        Get freq 'cube' table for collocation data
        """
        batch: str = self.batch
        if batch.endswith("rest"):
            batch = batch[:-4]
        else:
            batch = batch.rstrip("0123456789")
        return batch + "_freq"

    def _other_fields(self, feature: str, freq_table: str) -> str:
        """
        Generate the IS NULL lines for unused fields in collocation queries (uncubing)
        """
        fields: dict[str, int] = {}
        att: str
        data: dict[str, str | bool | dict[str, JSONObject]]
        config: dict[str, Any] = cast(dict[str, Any], self.config)
        layers_config: dict[str, Any] = config["layer"]
        token_info: dict[str, Any] = cast(dict[str, Any], layers_config[self.token])
        for att, data in token_info["attributes"].items():
            field = att
            if att == feature:
                continue
            if data["type"] in ("text", "dict"):
                field = field + "_id"
            fields[field] = 1
        if self.lang:
            for lay, info in layers_config.items():
                named = self.token + "@" + self.lang
                if lay.lower() != named.lower():
                    continue
                for att, data in info["attributes"].items():
                    field = att
                    if att == feature:
                        continue
                    if data["type"] in ("text", "jsonb"):
                        field = field + "_id"
                    fields[field] = 1

        if not fields:
            return ""

        formed = [sql_str("{}.{} IS NULL", freq_table, a) for a in fields]
        return " WHERE " + " AND ".join(formed)

    @staticmethod
    def _parse_window(window: dict[str, str]) -> str:
        """
        Parse the x..y format window into an SQL string
        """
        if not window:
            return ""
        # a, b = window.split("..", 1)
        a, b = (
            cast(str, window.get("leftSpan", "1")).strip(),
            cast(str, window.get("rightSpan", "1")).strip(),
        )
        center_left_ph = "{center_left}"
        center_right_ph = "{center_right}"
        if "*" in a and "*" in b:
            return ""
        elif "*" not in a and "*" in b:  # *..5
            return f">= {center_right_ph} + ({a})"
        elif "*" in a and "*" not in b:  # 3..*
            return f"<= {center_left_ph} + ({b})"
        else:  # 3..4
            return f"BETWEEN {center_left_ph} + ({a}) AND {center_right_ph} + ({b})"

    def collocation(
        self,
        i: int,
        label: str,
        result: JSONObject,
    ) -> tuple[str, ResultMetadata]:
        """
        Generate a string query and dict of query metadata

        self is the ResultsMaker object -- all this code could be methods on it,
        but danny put them here because that file is getting large...
        """
        # TODO: support list of references as "space"
        # space = cast(list[str], result.get("space", []))
        space = cast(str, result.get("space", ""))
        center = cast(str | None, result.get("center"))
        assert not (space and center), "Only one of space/center allowed!"
        center_is_seq = center and center in {
            x.sequence.label for x in cast(list[SQLSequence], self.r.sqlsequences)
        }
        center_meta = self.r.label_layer.get(center or "")
        assert (
            not center or center_is_seq or center_meta and center_meta[0] == self.token
        ), SyntaxError(
            "The center of a collocation must refer to a token or a sequence of tokens"
        )

        feat = cast(
            str, cast(dict, result.get("attribute", {})).get("reference", "form")
        )
        token_attribs = _get_all_attributes(self.token, self.config, self.lang)
        assert feat in token_attribs, ReferenceError(
            f"Could find no attribute named '{feat}' on the {self.token} layer."
        )
        tok_lab = f"_token_collocate{i}"
        tok_ref = self.r.sql.layer(tok_lab, self.token, pointer=True)
        tok_attr_ref = self.r.sql.attribute(tok_lab, self.token, feat, pointer=True)
        cte_tables = {"match_list": 1}
        cte_wheres = {}
        for tab, conds in tok_attr_ref.joins.items():
            cte_tables[tab] = 1
            for c in conds:
                cte_wheres[c] = 1

        if space:
            cte_wheres[sql_str(f"{tok_ref} = ANY(unnest({LR}))", space)] = 1
            # cte = f"""
            #     collocates{i} AS (
            #         SELECT {tok_attr_ref}
            #         FROM {' CROSS JOIN '.join(t for t in cte_tables)}
            #         WHERE {' AND '.join(w for w in cte_wheres)}),
            # """
            attr_ref_suffix = tok_attr_ref.ref.split(".")[-1]
            cte = sql_str(
                f"""
                collocates{i} AS (
                    SELECT unnest(match_list.{LR}) AS {attr_ref_suffix}
                    FROM match_list
                ),""",
                f"{space}_{feat}",
            )
        elif center:
            sql_center = sql.Identifier(center)
            center_left = (
                sql.Composed([sql_center, sql.SQL("[1]")])
                if center_is_seq
                else sql.Identifier(self.r.sql.layer(center, self.token).alias)
            )
            center_right = (
                sql.Composed(
                    [
                        sql_center,
                        sql.SQL("[array_length("),
                        sql_center,
                        sql.SQL(", 1)]"),
                    ]
                )
                if center_is_seq
                else center_left
            )
            windowed = sql_str(
                self._parse_window(
                    cast(
                        dict[str, str],
                        result.get("window", {"leftSpan": "*", "rightSpan": "*"}),
                    ),
                ),
                center_left=center_left,
                center_right=center_right,
            )
            seg_id = self.segment.lower() + "_id"
            if center_is_seq:
                center_seq = next(
                    x
                    for x in cast(list[SQLSequence], self.r.sqlsequences)
                    if x.sequence.label == center
                )
                first_fixed_token, *_ = next(t for t in center_seq.fixed_tokens)
                center_seg = self.r.sql.not_attribute(
                    first_fixed_token.label, self.token, seg_id
                )
                cte_wheres[sql_str(f"NOT {tok_ref} = ANY(match_list.{LR})", center)] = 1
                # cte_wheres[
                #     sql_str(
                #         f"{tok_ref} < match_list.{LR} OR {tok_ref} > match_list.{LR}",
                #         center_left,
                #         center_right,
                #     )
                # ] = 1
            else:
                center_seg = self.r.sql.not_attribute(center, self.token, seg_id)
                center_left_str = center_left._obj[0]  # dirty hack to retrieve str repr
                cte_wheres[
                    sql_str(f"{tok_ref} <> match_list.{LR}", center_left_str)
                ] = 1
            self.r.selects.add(center_seg.ref + sql_str(" AS {}", center_seg.alias))
            cte_wheres[
                sql_str(
                    f"{LR}.{LR} = match_list.{LR}",
                    tok_ref.alias,
                    seg_id,
                    center_seg.alias,
                )
            ] = 1
            cte_wheres[f"{tok_ref} {windowed}"] = 1
            cte = f"""
            collocates{i} AS (
                SELECT {tok_attr_ref}
                FROM {' CROSS JOIN '.join(t for t in cte_tables)}
                WHERE {' AND '.join(w for w in cte_wheres)}),
            """

        freq_n = self._freq_n_table()
        freq_table = self._freq_table()
        null_fields = self._other_fields(feat, freq_table)

        attr_ref = self.r.sql.attribute(
            f"collocates{i}", self.token, feat, pointer=False
        )
        attr_ref_pointer = self.r.sql.attribute(
            f"collocates{i}", self.token, feat, pointer=True
        )
        join_for_lookup_field = ""
        wheres_for_lookup_field = ""
        if len(attr_ref.joins) > 1:
            tab, conds = next((t, c) for t, c in attr_ref.joins.items() if c)
            join_for_lookup_field = f"CROSS JOIN {tab}"
            wheres_for_lookup_field = " WHERE " + " AND ".join(c for c in conds)
            wheres_for_lookup_field = re.sub(
                sql_str("{}", f"collocates{i}"), "x", wheres_for_lookup_field
            )
        feat = attr_ref_pointer.ref.split(".")[-1]

        out = sql_str(
            f"""
            {cte}
            resXn{i} AS (SELECT count(*) AS freq FROM collocates{i}),
            res{i} AS
                (SELECT {i}::int2 AS rstype,
                    jsonb_build_array({LR}, o, e)
                FROM (SELECT {attr_ref} AS {LR}, o, 1. * x.freq / {freq_n}.freq * resXn{i}.freq AS e
                    FROM (SELECT {attr_ref_pointer}, freq, count(*) AS o
                        FROM collocates{i}
                        JOIN {self.schema}.{freq_table} USING ({feat})
                        {null_fields}
                        GROUP BY {feat}, freq) x
                            {join_for_lookup_field}
                            CROSS JOIN {self.schema}.{freq_n}
                            CROSS JOIN resXn{i}
                            {wheres_for_lookup_field}) x)
        """,
            attr_ref.alias,
            attr_ref.alias,
        )

        meta_attribs: list[dict[str, str]] = [
            {"name": "Text", "type": "str"},
            {"name": "O", "type": "int"},
            {"name": "E", "type": "real"},
        ]

        meta: ResultMetadata = {
            "attributes": meta_attribs,
            "name": label,
            "type": "collocation",
        }
        return out, meta
