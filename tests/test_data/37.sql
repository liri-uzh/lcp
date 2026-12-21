WITH RECURSIVE fixed_parts AS
  (SELECT "m"."char_range" AS "m_char_range",
          "m"."meeting_id" AS "m",
          "m"."year" AS "m_year",
          "s"."char_range" AS "s_char_range",
          "s"."sentence_id" AS "s",
          "t"."char_range" AS "t_char_range",
          "t"."word_id" AS "t",
          "t_lemma"."lemma" AS "t_lemma"
   FROM "openparl_v5_0538f19753ba4303873463b0d6b3dace_1".sentence8 AS s
   CROSS JOIN "openparl_v5_0538f19753ba4303873463b0d6b3dace_1"."meeting" "m"
   CROSS JOIN "openparl_v5_0538f19753ba4303873463b0d6b3dace_1"."word8" "t"
   CROSS JOIN "openparl_v5_0538f19753ba4303873463b0d6b3dace_1"."word_lemma" "t_lemma"
   WHERE "m"."char_range" && "s"."char_range"
     AND "s"."sentence_id" = "t"."sentence_id"
     AND "t_lemma"."lemma" = 'Schweiz'
     AND "t_lemma"."lemma_id" = "t"."lemma_id"
     AND ((("m"."year")::text)::numeric <= 2025
          AND (("m"."year")::text)::numeric >= 2015) ),
               match_list AS
  (SELECT "m_char_range",
          "m_year",
          "s",
          "s_char_range",
          "t"
   FROM fixed_parts),
               res1 AS
  (SELECT DISTINCT 1::int2 AS rstype,
                   jsonb_build_array("s", jsonb_build_array("t") , array[lower(match_list."s_char_range"), upper(match_list."s_char_range")])
   FROM match_list) ,
               res2_count_word_m AS
  (SELECT "m"."year" AS "g0",
          count("word_m") AS v0
   FROM "openparl_v5_0538f19753ba4303873463b0d6b3dace_1"."word8" "word_m"
   CROSS JOIN "openparl_v5_0538f19753ba4303873463b0d6b3dace_1"."meeting" "m"
   WHERE "m"."char_range" && "word_m"."char_range"
     AND "m"."meeting_id" IN
       (SELECT DISTINCT m
        FROM fixed_parts)
   GROUP BY ("m"."year")),
               res2_g0 AS
  (SELECT "match_list"."m_year" AS "g0",
          count(DISTINCT t) AS v0,
          1.0 * count(DISTINCT t) / MIN("res2_count_word_m"."v0") AS v1
   FROM "match_list"
   CROSS JOIN res2_count_word_m
   WHERE res2_count_word_m."g0" = match_list."m_year"
   GROUP BY ("match_list"."m_year")),
               res2 AS
  (SELECT 2::int2 AS rstype,
          jsonb_build_array(FALSE, "res2_g0"."g0", res2_g0.v0, res2_count_word_m.v0, res2_g0.v1)
   FROM "res2_g0"
   JOIN "res2_count_word_m" ON ("res2_g0"."g0" = "res2_count_word_m"."g0")) ,
               res0 AS
  (SELECT 0::int2 AS rstype,
          jsonb_build_array(count(match_list.*))
   FROM match_list)
SELECT *
FROM res0
UNION ALL
SELECT *
FROM res1
UNION ALL
SELECT *
FROM res2 ;