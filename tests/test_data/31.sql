WITH "t2_lemma" AS
  (SELECT "lemma",
          "lemma_id"
   FROM "bnc1"."lemma" "t2_lemma"
   WHERE "t2_lemma"."lemma" = 'true'),
     "t3_form" AS
  (SELECT "form",
          "form_id"
   FROM "bnc1"."form" "t3_form"
   WHERE "t3_form"."form" ~ '^d'),
     ngram AS
  (SELECT "t1"."xpos2" AS "t1_xpos2",
          "t1"."segment_id" AS "t1_segment_id",
          "t1"."form_id" AS "t1_form",
          LEAD("t1"."xpos2", 1) OVER (
                                      ORDER BY "t1"."token_id") AS "t2_xpos2",
          LEAD("t1"."lemma_id", 1) OVER (
                                         ORDER BY "t1"."token_id") AS "t2_lemma",
          LEAD("t1"."segment_id", 1) OVER (
                                           ORDER BY "t1"."token_id") AS "t2_segment_id",
          LEAD("t1"."form_id", 1) OVER (
                                        ORDER BY "t1"."token_id") AS "t2_form",
          LEAD("t1"."xpos2", 2) OVER (
                                      ORDER BY "t1"."token_id") AS "t3_xpos2",
          LEAD("t1"."form_id", 2) OVER (
                                        ORDER BY "t1"."token_id") AS "t3_form",
          LEAD("t1"."segment_id", 2) OVER (
                                           ORDER BY "t1"."token_id") AS "t3_segment_id"
   FROM "bnc1"."tokenrest" "t1"
   CROSS JOIN "bnc1"."fts_vectorrest" AS "vec"
   WHERE "vec"."vector" @@ E'7ART <1> (2true & 7ADJ) <1> (1d:* & 7SUBST)'
     AND "vec"."segment_id" = "t1"."segment_id" ),
     res1 AS
  (SELECT 1::int2 AS rstype,
          jsonb_build_array(FALSE, "t1_form"."form", "t2_form"."form", "t3_form"."form", count(*))
   FROM ngram ng
   CROSS JOIN "t2_lemma"
   CROSS JOIN "t3_form"
   CROSS JOIN "bnc1"."document" "d"
   CROSS JOIN "bnc1"."segmentrest" "s"
   CROSS JOIN "bnc1"."form" "t1_form"
   CROSS JOIN "bnc1"."form" "t2_form"
   WHERE "d"."meta"->>'classCode' ~ '^W'
     AND "t1_form"."form_id" = "ng"."t1_form"
     AND "t2_form"."form_id" = "ng"."t2_form"
     AND "t3_form"."form_id" = "ng"."t3_form"
     AND "ng"."t1_segment_id" = "s"."segment_id"
     AND "d"."char_range" && "s"."char_range"
     AND "ng"."t1_xpos2" = 'ART'
     AND "ng"."t2_segment_id" = "ng"."t1_segment_id"
     AND "ng"."t2_xpos2" = 'ADJ'
     AND "t2_lemma"."lemma_id" = "ng"."t2_lemma"
     AND "ng"."t3_segment_id" = "ng"."t1_segment_id"
     AND "ng"."t3_xpos2" = 'SUBST'
   GROUP BY "t1_form"."form",
            "t2_form"."form",
            "t3_form"."form"),
     res0 AS
  (SELECT 0::int2 AS rstype,
          jsonb_build_array(count(res1.*))
   FROM res1)
SELECT *
FROM res0
UNION ALL
SELECT *
FROM res1 ;