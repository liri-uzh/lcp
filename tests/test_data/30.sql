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
      WHERE vec.vector @@ '1a'
        AND vec.vector @@ '1d:*'
        AND vec.vector @@ '1a <1> 1d:*') AS fts_vector_s
   CROSS JOIN "bnc1"."segmentrest" "s"
   CROSS JOIN "bnc1"."tokenrest" "t1"
   CROSS JOIN "bnc1"."form" "t1_form"
   CROSS JOIN "bnc1"."tokenrest" "t2"
   CROSS JOIN "bnc1"."form" "t2_form"
   WHERE "fts_vector_s"."segment_id" = "s"."segment_id"
     AND "s"."segment_id" = "t1"."segment_id"
     AND "t1_form"."form" = 'a'
     AND "s"."segment_id" = "t2"."segment_id"
     AND "t2_form"."form" ~ '^d'
     AND "t1_form"."form_id" = "t1"."form_id"
     AND "t2"."token_id" - "t1"."token_id" = 1
     AND "t2_form"."form_id" = "t2"."form_id" ),
               gather AS
  (SELECT "s",
          "s_char_range",
          "t1",
          "t1_char_range",
          "t1_form",
          "t2",
          "t2_char_range",
          "t2_form"
   FROM fixed_parts) ,
               match_list AS
  (SELECT "t1_form",
          "t2_form"
   FROM gather),
               res1_g0_g1 AS
  (SELECT "match_list"."t1_form" AS "g0",
          "match_list"."t2_form" AS "g1",
          count(*) AS v0
   FROM "match_list"
   GROUP BY ("match_list"."t1_form",
             "match_list"."t2_form")),
               res1 AS
  (SELECT 1::int2 AS rstype,
          jsonb_build_array(FALSE, "res1_g0_g1"."g0", "res1_g0_g1"."g1", res1_g0_g1.v0)
   FROM "res1_g0_g1") ,
               res0 AS
  (SELECT 0::int2 AS rstype,
          jsonb_build_array(count(match_list.*))
   FROM match_list)
SELECT *
FROM res0
UNION ALL
SELECT *
FROM res1 ;