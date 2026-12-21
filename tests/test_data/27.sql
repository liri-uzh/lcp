WITH RECURSIVE fixed_parts AS
  (SELECT "s"."char_range" AS "s_char_range",
          "s"."segment_id" AS "s",
          "t1"."char_range" AS "t1_char_range",
          "t1"."token_id" AS "t1",
          "t1_form"."form" AS "t1_form",
          "t2"."char_range" AS "t2_char_range",
          "t2"."token_id" AS "t2",
          "t2_form"."form" AS "t2_form"
   FROM
     (SELECT Segment_id
      FROM bnc1.fts_vectorrest vec
      WHERE vec.vector @@ '(!1a|1a) <1> (!1a|1a)') AS fts_vector_s
   CROSS JOIN "bnc1"."tokenrest" "t1"
   CROSS JOIN "bnc1"."form" "t1_form"
   CROSS JOIN "bnc1"."tokenrest" "t2"
   CROSS JOIN "bnc1"."form" "t2_form"
   CROSS JOIN "bnc1"."segmentrest" "s"
   WHERE "fts_vector_s"."segment_id" = "s"."segment_id"
     AND "s"."segment_id" = "t1"."segment_id"
     AND "s"."segment_id" = "t2"."segment_id"
     AND "t1_form"."form_id" = "t1"."form_id"
     AND "t2"."token_id" - "t1"."token_id" = 1
     AND "t2_form"."form_id" = "t2"."form_id"
     AND (("t1_form"."form" = 'a'
           AND "t2_form"."form" = 'cat')
          OR ("t1_form"."form" = 'the'
              AND "t2_form"."form" = 'dog')) ),
               gather AS
  (SELECT "s",
          "s_char_range",
          "t1",
          "t1_char_range",
          "t1_form",
          "t2",
          "t2_char_range",
          "t2_form",
          fixed_parts.t1 AS min_seq,
          fixed_parts.t2 AS max_seq
   FROM fixed_parts) ,
               match_list AS
  (SELECT "s",
          "s_char_range",
          "t1",
          "t2",
          ARRAY
     (SELECT "t"."token_id"
      FROM "bnc1"."tokenrest" "t"
      WHERE "t"."segment_id" = gather."s"
        AND "t"."token_id" BETWEEN gather."min_seq"::bigint AND gather."max_seq"::bigint) AS "seq"
   FROM gather),
               res1 AS
  (SELECT DISTINCT 1::int2 AS rstype,
                   jsonb_build_array("s", jsonb_build_array("seq") , array[lower(match_list."s_char_range"), upper(match_list."s_char_range")])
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