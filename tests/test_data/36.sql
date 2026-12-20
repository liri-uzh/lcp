WITH res1 AS
  (SELECT 1::int2 AS rstype,
          jsonb_build_array(FALSE, "d"."year", "d"."meta"->>'mediaKanton', sum(greatest(0, jsonb_array_length("n gram".content) - 1)))
   FROM "swissdox_epti_0538f19753ba4303873463b0d6b3dace_2"."document" "d"
   CROSS JOIN LATERAL
     (SELECT *
      FROM "swissdox_epti_0538f19753ba4303873463b0d6b3dace_2"."segment8" "s"
      WHERE "d"."char_range" && "s"."char_range") "s"
   CROSS JOIN "swissdox_epti_0538f19753ba4303873463b0d6b3dace_2"."prepared_segment" "n gram"
   WHERE ("s"."segment_id" = "n gram"."segment_id")
     AND ("d"."language" = 'de')
     AND ("d"."meta"->>'textRegion' = 'nordwestschweiz')
   GROUP BY ("d"."year",
             "d"."meta"->>'mediaKanton')),
     res0 AS
  (SELECT 0::int2 AS rstype,
          jsonb_build_array(count(res1.*))
   FROM res1)
SELECT *
FROM res0
UNION ALL
SELECT *
FROM res1 ;