WITH RECURSIVE fixed_parts AS
  (SELECT "s"."char_range" AS "s_char_range",
          "s"."segment_id" AS "s"
   FROM
     (SELECT Segment_id
      FROM bnc1.fts_vectorrest vec
      WHERE (vec.vector @@ '1movie'
             OR (vec.vector @@ '1the'
                 AND vec.vector @@ '1dog'
                 AND vec.vector @@ '1the <1> 1dog'))) AS fts_vector_s
   CROSS JOIN "bnc1"."segmentrest" "s"
   WHERE "fts_vector_s"."segment_id" = "s"."segment_id" ),
               disjunction0 AS
  (SELECT fixed_parts."s" AS "s",
          fixed_parts."s_char_range" AS "s_char_range",
          jsonb_build_array(anonymous.Token_id) AS disjunction_matches
   FROM fixed_parts
   CROSS JOIN "bnc1"."tokenrest" "anonymous"
   CROSS JOIN "bnc1"."form" "anonymous_form"
   WHERE "anonymous_form"."form_id" = "anonymous"."form_id"
     AND "s" = "anonymous"."segment_id"
     AND "anonymous_form"."form" = 'movie'
   UNION ALL SELECT fixed_parts."s" AS "s",
                    fixed_parts."s_char_range" AS "s_char_range",
                    jsonb_build_array("anonymous2"."token_id", "anonymous3"."token_id") AS disjunction_matches
   FROM fixed_parts
   CROSS JOIN "bnc1"."tokenrest" "anonymous2"
   CROSS JOIN "bnc1"."tokenrest" "anonymous3"
   JOIN "bnc1"."form" "anonymous2_form" ON "anonymous2_form"."form_id" = "anonymous2"."form_id"
   JOIN "bnc1"."form" "anonymous3_form" ON "anonymous3_form"."form_id" = "anonymous3"."form_id"
   WHERE "s" = "anonymous2"."segment_id"
     AND "anonymous2_form"."form" = 'the'
     AND "anonymous2_form"."form_id" = "anonymous2"."form_id"
     AND "s" = "anonymous3"."segment_id"
     AND "anonymous3_form"."form" = 'dog'
     AND "anonymous3_form"."form_id" = "anonymous3"."form_id"
     AND "anonymous3"."token_id" - "anonymous2"."token_id" = 1),
               match_list AS
  (SELECT "disjunction_matches",
          "s",
          "s_char_range"
   FROM disjunction0),
               res1 AS
  (SELECT DISTINCT 1::int2 AS rstype,
                   jsonb_build_array("s", jsonb_build_array(disjunction_matches) , array[lower(match_list."s_char_range"), upper(match_list."s_char_range")])
   FROM match_list) ,
               res0 AS
  (SELECT 0::int2 AS rstype,
          jsonb_build_array(count(match_list.*))
   FROM match_list)
SELECT *
FROM res0
UNION ALL
SELECT *
FROM res1 ;