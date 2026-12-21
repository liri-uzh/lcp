WITH RECURSIVE fixed_parts AS
  (SELECT "s"."char_range" AS "s_char_range",
          "s"."segment_id" AS "s",
          "t1"."char_range" AS "t1_char_range",
          "t1"."token_id" AS "t1",
          "t1"."xpos2" AS "t1_xpos2",
          "t1_form"."form" AS "t1_form",
          "t2"."char_range" AS "t2_char_range",
          "t2"."token_id" AS "t2",
          "t2_form"."form" AS "t2_form"
   FROM "bnc1".segmentrest AS s
   CROSS JOIN "bnc1"."tokenrest" "t1"
   CROSS JOIN "bnc1"."form" "t1_form"
   CROSS JOIN "bnc1"."tokenrest" "t2"
   CROSS JOIN "bnc1"."form" "t2_form"
   WHERE "s"."segment_id" = "t1"."segment_id"
     AND "t1_form"."form" = 'a'
     AND "s"."segment_id" = "t2"."segment_id"
     AND "t2_form"."form" = 'dog'
     AND "t1_form"."form_id" = "t1"."form_id"
     AND "t2_form"."form_id" = "t2"."form_id"
     AND ("t1"."xpos2" = 'ART'
          OR "t1"."xpos2" = 'PRON') ),
               match_list AS
  (SELECT "s",
          "s_char_range",
          "t1",
          "t2"
   FROM fixed_parts),
               res1 AS
  (SELECT DISTINCT 1::int2 AS rstype,
                   jsonb_build_array("s", jsonb_build_array("t1", "t2") , array[lower(match_list."s_char_range"), upper(match_list."s_char_range")])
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
