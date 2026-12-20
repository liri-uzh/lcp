WITH "t_form" AS
  (SELECT "form",
          "form_id"
   FROM "swissdox_epti_0538f19753ba4303873463b0d6b3dace_2"."token_form" "t_form"
   WHERE "t_form"."form" = 'die'),
     "t1_form" AS
  (SELECT "form",
          "form_id"
   FROM "swissdox_epti_0538f19753ba4303873463b0d6b3dace_2"."token_form" "t1_form"
   WHERE "t1_form"."form" = 'Schule'),
     ngram AS
  (SELECT "t"."form_id" AS "t_form",
          "t"."segment_id" AS "t_segment_id",
          LEAD("t"."form_id", 1) OVER (
                                       ORDER BY "t"."token_id") AS "t1_form",
          LEAD("t"."segment_id", 1) OVER (
                                          ORDER BY "t"."token_id") AS "t1_segment_id"
   FROM "swissdox_epti_0538f19753ba4303873463b0d6b3dace_2"."token8" "t"
   CROSS JOIN "swissdox_epti_0538f19753ba4303873463b0d6b3dace_2"."fts_vector8" AS "vec"
   WHERE "vec"."vector" @@ E'1die <1> 1Schule'
     AND "vec"."segment_id" = "t"."segment_id" ),
     res1 AS
  (SELECT 1::int2 AS rstype,
          jsonb_build_array(FALSE, "d"."year", "d"."meta"->>'mediaKanton', count(*))
   FROM ngram ng
   CROSS JOIN "t_form"
   CROSS JOIN "t1_form"
   CROSS JOIN "swissdox_epti_0538f19753ba4303873463b0d6b3dace_2"."document" "d"
   CROSS JOIN "swissdox_epti_0538f19753ba4303873463b0d6b3dace_2"."segment8" "s"
   WHERE "d"."language" = 'de'
     AND "d"."meta"->>'textRegion' = 'nordwestschweiz'
     AND "ng"."t_segment_id" = "s"."segment_id"
     AND "d"."char_range" && "s"."char_range"
     AND "t_form"."form_id" = "ng"."t_form"
     AND "ng"."t1_segment_id" = "ng"."t_segment_id"
     AND "t1_form"."form_id" = "ng"."t1_form"
   GROUP BY "d"."year",
            "d"."meta"->>'mediaKanton'),
     res0 AS
  (SELECT 0::int2 AS rstype,
          jsonb_build_array(count(res1.*))
   FROM res1)
SELECT *
FROM res0
UNION ALL
SELECT *
FROM res1 ;
