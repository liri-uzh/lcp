WITH res1 AS
  (SELECT 1::int2 AS rstype,
          jsonb_build_array(FALSE, "d"."year", "t_form"."form", count(*))
   FROM "swissdox_epti_0538f19753ba4303873463b0d6b3dace_2"."document" "d"
   CROSS JOIN LATERAL
     (SELECT *
      FROM "swissdox_epti_0538f19753ba4303873463b0d6b3dace_2"."segment8" "s"
      WHERE "d"."char_range" && "s"."char_range") "s"
   JOIN "swissdox_epti_0538f19753ba4303873463b0d6b3dace_2"."token8" "t" ON ("t"."segment_id" = "s"."segment_id")
   CROSS JOIN "swissdox_epti_0538f19753ba4303873463b0d6b3dace_2"."token_form" "t_form"
   WHERE ("t_form"."form_id" = "t"."form_id")
     AND ("t_form"."form" = 'Lehrer')
     AND ("d"."language" = 'de')
   GROUP BY ("d"."year",
             "t_form"."form")),
     res0 AS
  (SELECT 0::int2 AS rstype,
          jsonb_build_array(count(res1.*))
   FROM res1)
SELECT *
FROM res0
UNION ALL
SELECT *
FROM res1 ;