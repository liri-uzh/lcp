WITH "t1_form" AS
  (SELECT "form",
          "form_id"
   FROM "bnc1"."form" "t1_form"
   WHERE "t1_form"."form" = 'a'),
     "t2_form" AS
  (SELECT "form",
          "form_id"
   FROM "bnc1"."form" "t2_form"
   WHERE "t2_form"."form" ~ '^d'),
     ngram AS
  (SELECT "t1"."form_id" AS "t1_form",
          "t1"."segment_id" AS "t1_segment_id",
          LEAD("t1"."form_id", 1) OVER (
                                        ORDER BY "t1"."token_id") AS "t2_form",
          LEAD("t1"."segment_id", 1) OVER (
                                           ORDER BY "t1"."token_id") AS "t2_segment_id"
   FROM "bnc1"."tokenrest" "t1"
   CROSS JOIN "bnc1"."fts_vectorrest" AS "vec"
   WHERE "vec"."vector" @@ E'1a <1> 1d:*'
     AND "vec"."segment_id" = "t1"."segment_id" ),
     res1 AS
  (SELECT 1::int2 AS rstype,
          jsonb_build_array(FALSE, "t1_form"."form", "t2_form"."form", count(*))
   FROM ngram ng
   CROSS JOIN "t1_form"
   CROSS JOIN "t2_form"
   CROSS JOIN "bnc1"."segmentrest" "s"
   WHERE "t1_form"."form_id" = "ng"."t1_form"
     AND "t2_form"."form_id" = "ng"."t2_form"
     AND "ng"."t1_segment_id" = "s"."segment_id"
     AND "ng"."t2_segment_id" = "ng"."t1_segment_id"
   GROUP BY "t1_form"."form",
            "t2_form"."form"),
     res0 AS
  (SELECT 0::int2 AS rstype,
          jsonb_build_array(count(res1.*))
   FROM res1)
SELECT *
FROM res0
UNION ALL
SELECT *
FROM res1 ;
