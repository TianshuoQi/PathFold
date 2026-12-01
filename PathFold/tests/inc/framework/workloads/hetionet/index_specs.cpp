/**
 * Copyright 2026 The PathFold Authors.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */
#include "framework/spec_builders.h"
#include "framework/workload_specs.h"

namespace inc_test {
namespace {
using namespace spec_builders;

EdgeVariant hetEdge(std::string source, std::string label, std::string destination) {
  auto variant = edge(std::move(source), std::move(label), std::move(destination),
                      {"metaedge"});
  variant.delete_by_properties = true;
  return variant;
}

EdgeGroup hetBindsCbG() {
  return group("BINDS_CbG", {hetEdge("Compound", "BINDS_CbG", "Gene")});
}

EdgeGroup hetExpressesAeG() {
  return group("EXPRESSES_AeG", {hetEdge("Anatomy", "EXPRESSES_AeG", "Gene")});
}

EdgeGroup hetInteractsGiG() {
  return group("INTERACTS_GiG", {hetEdge("Gene", "INTERACTS_GiG", "Gene")});
}

EdgeGroup hetDownregulatesCdG() {
  return group("DOWNREGULATES_CdG",
               {hetEdge("Compound", "DOWNREGULATES_CdG", "Gene")});
}

EdgeGroup hetUpregulatesCuG() {
  return group("UPREGULATES_CuG",
               {hetEdge("Compound", "UPREGULATES_CuG", "Gene")});
}

EdgeGroup hetIncludesPCiC() {
  return group("INCLUDES_PCiC",
               {hetEdge("PharmacologicClass", "INCLUDES_PCiC", "Compound")});
}

EdgeGroup hetResemblesCrC() {
  return group("RESEMBLES_CrC",
               {hetEdge("Compound", "RESEMBLES_CrC", "Compound")});
}

EdgeGroup hetTreatsCtD() {
  return group("TREATS_CtD", {hetEdge("Compound", "TREATS_CtD", "Disease")});
}

EdgeGroup hetPalliatesCpD() {
  return group("PALLIATES_CpD", {hetEdge("Compound", "PALLIATES_CpD", "Disease")});
}

EdgeGroup hetDownregulatesDdG() {
  return group("DOWNREGULATES_DdG",
               {hetEdge("Disease", "DOWNREGULATES_DdG", "Gene")});
}

EdgeGroup hetLocalizesDlA() {
  return group("LOCALIZES_DlA", {hetEdge("Disease", "LOCALIZES_DlA", "Anatomy")});
}

EdgeGroup hetPresentsDpS() {
  return group("PRESENTS_DpS", {hetEdge("Disease", "PRESENTS_DpS", "Symptom")});
}

EdgeGroup hetUpregulatesDuG() {
  return group("UPREGULATES_DuG", {hetEdge("Disease", "UPREGULATES_DuG", "Gene")});
}

EdgeGroup hetParticipatesGpBP() {
  return group("PARTICIPATES_GpBP",
               {hetEdge("Gene", "PARTICIPATES_GpBP", "BiologicalProcess")});
}

EdgeGroup hetParticipatesGpPW() {
  return group("PARTICIPATES_GpPW",
               {hetEdge("Gene", "PARTICIPATES_GpPW", "Pathway")});
}

}  // namespace

std::vector<IndexSpec> hetionetIndexSpecs() {
  std::vector<IndexSpec> specs = {
      {"hetionet_2-01-CbGaD",
       {"MATCH (g:Gene) RETURN g.id, g.het_binds_cbg_from_compound_count"},
       {withFillTargets(hetBindsCbG(), {"Gene(het_binds_cbg_from_compound_count)"})},
       dropProperties({{"Gene", "het_binds_cbg_from_compound_count"}})},
      {"hetionet_2-02-CdGuD",
       {"MATCH (g:Gene) RETURN g.id, g.het_downregulates_cdg_from_compound_count"},
       {withFillTargets(hetDownregulatesCdG(), {"Gene(het_downregulates_cdg_from_compound_count)"})},
       dropProperties({{"Gene", "het_downregulates_cdg_from_compound_count"}})},
      {"hetionet_2-03-CrCtD",
       {"MATCH (c:Compound) RETURN c.id, c.het_resembles_crc_from_compound_count"},
       {withFillTargets(hetResemblesCrC(), {"Compound(het_resembles_crc_from_compound_count)"})},
       dropProperties({{"Compound", "het_resembles_crc_from_compound_count"}})},
      {"hetionet_2-04-CtDrD",
       {"MATCH (d:Disease) RETURN d.id, d.het_treats_ctd_from_compound_count"},
       {withFillTargets(hetTreatsCtD(), {"Disease(het_treats_ctd_from_compound_count)"})},
       dropProperties({{"Disease", "het_treats_ctd_from_compound_count"}})},
      {"hetionet_2-05-CuGdD",
       {"MATCH (g:Gene) RETURN g.id, g.het_upregulates_cug_from_compound_count"},
       {withFillTargets(hetUpregulatesCuG(), {"Gene(het_upregulates_cug_from_compound_count)"})},
       dropProperties({{"Gene", "het_upregulates_cug_from_compound_count"}})},
      {"hetionet_3-04-CcSEcCtD",
       {"MATCH (s:SideEffect) RETURN s.id, s.het_causes_ccse_from_compound_count"},
       {withFillTargets(group("CAUSES_CcSE", {hetEdge("Compound", "CAUSES_CcSE", "SideEffect")}),
                        {"SideEffect(het_causes_ccse_from_compound_count)"})},
       dropProperties({{"SideEffect", "het_causes_ccse_from_compound_count"}})},
      {"hetionet_3-01-CbGbCtD",
       {"MATCH (c:Compound) RETURN c.id, "
        "c.het_binds_cbg_binds_cbg_from_compound_count"},
       {withFillTargets(
           hetBindsCbG(),
           {"Compound(het_binds_cbg_binds_cbg_from_compound_count)"})},
       dropProperties(
           {{"Compound", "het_binds_cbg_binds_cbg_from_compound_count"}})},
      {"hetionet_3-02-CbGeAlD",
       {"MATCH (a:Anatomy) RETURN a.id, "
        "a.het_binds_cbg_expresses_aeg_from_compound_count"},
       {withFillTargets(
            hetBindsCbG(),
            {"Anatomy(het_binds_cbg_expresses_aeg_from_compound_count)"}),
        withFillTargets(
            hetExpressesAeG(),
            {"Anatomy(het_binds_cbg_expresses_aeg_from_compound_count)"})},
       dropProperties(
           {{"Anatomy", "het_binds_cbg_expresses_aeg_from_compound_count"}})},
      {"hetionet_3-03-CbGiGaD",
       {"MATCH (g:Gene) RETURN g.id, "
        "g.het_binds_cbg_interacts_gig_from_compound_count"},
       {withFillTargets(
            hetBindsCbG(),
            {"Gene(het_binds_cbg_interacts_gig_from_compound_count)"}),
        withFillTargets(
            hetInteractsGiG(),
            {"Gene(het_binds_cbg_interacts_gig_from_compound_count)"})},
       dropProperties(
           {{"Gene", "het_binds_cbg_interacts_gig_from_compound_count"}})},
      {"hetionet_3-05-CdGdCtD",
       {"MATCH (c:Compound) RETURN c.id, "
        "c.het_downregulates_cdg_downregulates_cdg_from_compound_count"},
       {withFillTargets(hetDownregulatesCdG(),
                        {"Compound(het_downregulates_cdg_downregulates_cdg_"
                         "from_compound_count)"})},
       dropProperties(
           {{"Compound",
             "het_downregulates_cdg_downregulates_cdg_from_compound_count"}})},
      {"hetionet_3-06-CdGuCtD",
       {"MATCH (c:Compound) RETURN c.id, "
        "c.het_downregulates_cdg_upregulates_cug_from_compound_count"},
       {withFillTargets(hetDownregulatesCdG(),
                        {"Compound(het_downregulates_cdg_upregulates_cug_from_"
                         "compound_count)"}),
        withFillTargets(hetUpregulatesCuG(),
                        {"Compound(het_downregulates_cdg_upregulates_cug_from_"
                         "compound_count)"})},
       dropProperties(
           {{"Compound",
             "het_downregulates_cdg_upregulates_cug_from_compound_count"}})},
      {"hetionet_3-07-CiPCiCtD",
       {"MATCH (c:Compound) RETURN c.id, "
        "c.het_includes_pcic_includes_pcic_from_compound_count"},
       {withFillTargets(
           hetIncludesPCiC(),
           {"Compound(het_includes_pcic_includes_pcic_from_compound_count)"})},
       dropProperties(
           {{"Compound",
             "het_includes_pcic_includes_pcic_from_compound_count"}})},
      {"hetionet_3-08-CpDpCtD",
       {"MATCH (c:Compound) RETURN c.id, "
        "c.het_palliates_cpd_palliates_cpd_from_compound_count"},
       {withFillTargets(
           hetPalliatesCpD(),
           {"Compound(het_palliates_cpd_palliates_cpd_from_compound_count)"})},
       dropProperties(
           {{"Compound",
             "het_palliates_cpd_palliates_cpd_from_compound_count"}})},
      {"hetionet_3-09-CrCrCtD",
       {"MATCH (c:Compound) RETURN c.id, "
        "c.het_resembles_crc_resembles_crc_from_compound_count"},
       {withFillTargets(
           hetResemblesCrC(),
           {"Compound(het_resembles_crc_resembles_crc_from_compound_count)"})},
       dropProperties(
           {{"Compound",
             "het_resembles_crc_resembles_crc_from_compound_count"}})},
      {"hetionet_3-10-CrCbGaD",
       {"MATCH (g:Gene) RETURN g.id, "
        "g.het_resembles_crc_binds_cbg_from_compound_count"},
       {withFillTargets(
            hetResemblesCrC(),
            {"Gene(het_resembles_crc_binds_cbg_from_compound_count)"}),
        withFillTargets(
            hetBindsCbG(),
            {"Gene(het_resembles_crc_binds_cbg_from_compound_count)"})},
       dropProperties(
           {{"Gene", "het_resembles_crc_binds_cbg_from_compound_count"}})},
      {"hetionet_3-11-CtDdGdD",
       {"MATCH (g:Gene) RETURN g.id, "
        "g.het_treats_ctd_downregulates_ddg_from_compound_count"},
       {withFillTargets(
            hetTreatsCtD(),
            {"Gene(het_treats_ctd_downregulates_ddg_from_compound_count)"}),
        withFillTargets(
            hetDownregulatesDdG(),
            {"Gene(het_treats_ctd_downregulates_ddg_from_compound_count)"})},
       dropProperties(
           {{"Gene", "het_treats_ctd_downregulates_ddg_from_compound_count"}})},
      {"hetionet_3-12-CtDdGuD",
       {"MATCH (g:Gene) RETURN g.id, "
        "g.het_treats_ctd_downregulates_ddg_from_compound_count"},
       {withFillTargets(
            hetTreatsCtD(),
            {"Gene(het_treats_ctd_downregulates_ddg_from_compound_count)"}),
        withFillTargets(
            hetDownregulatesDdG(),
            {"Gene(het_treats_ctd_downregulates_ddg_from_compound_count)"})},
       dropProperties(
           {{"Gene", "het_treats_ctd_downregulates_ddg_from_compound_count"}})},
      {"hetionet_3-13-CtDlAlD",
       {"MATCH (a:Anatomy) RETURN a.id, "
        "a.het_treats_ctd_localizes_dla_from_compound_count"},
       {withFillTargets(
            hetTreatsCtD(),
            {"Anatomy(het_treats_ctd_localizes_dla_from_compound_count)"}),
        withFillTargets(
            hetLocalizesDlA(),
            {"Anatomy(het_treats_ctd_localizes_dla_from_compound_count)"})},
       dropProperties(
           {{"Anatomy", "het_treats_ctd_localizes_dla_from_compound_count"}})},
      {"hetionet_3-14-CtDpSpD",
       {"MATCH (s:Symptom) RETURN s.id, "
        "s.het_treats_ctd_presents_dps_from_compound_count"},
       {withFillTargets(
            hetTreatsCtD(),
            {"Symptom(het_treats_ctd_presents_dps_from_compound_count)"}),
        withFillTargets(
            hetPresentsDpS(),
            {"Symptom(het_treats_ctd_presents_dps_from_compound_count)"})},
       dropProperties(
           {{"Symptom", "het_treats_ctd_presents_dps_from_compound_count"}})},
      {"hetionet_3-15-CtDuGdD",
       {"MATCH (g:Gene) RETURN g.id, "
        "g.het_treats_ctd_upregulates_dug_from_compound_count"},
       {withFillTargets(
            hetTreatsCtD(),
            {"Gene(het_treats_ctd_upregulates_dug_from_compound_count)"}),
        withFillTargets(
            hetUpregulatesDuG(),
            {"Gene(het_treats_ctd_upregulates_dug_from_compound_count)"})},
       dropProperties(
           {{"Gene", "het_treats_ctd_upregulates_dug_from_compound_count"}})},
      {"hetionet_3-16-CtDuGuD",
       {"MATCH (g:Gene) RETURN g.id, "
        "g.het_treats_ctd_upregulates_dug_from_compound_count"},
       {withFillTargets(
            hetTreatsCtD(),
            {"Gene(het_treats_ctd_upregulates_dug_from_compound_count)"}),
        withFillTargets(
            hetUpregulatesDuG(),
            {"Gene(het_treats_ctd_upregulates_dug_from_compound_count)"})},
       dropProperties(
           {{"Gene", "het_treats_ctd_upregulates_dug_from_compound_count"}})},
      {"hetionet_3-17-CuGdCtD",
       {"MATCH (c:Compound) RETURN c.id, "
        "c.het_upregulates_cug_downregulates_cdg_from_compound_count"},
       {withFillTargets(hetUpregulatesCuG(),
                        {"Compound(het_upregulates_cug_downregulates_cdg_from_"
                         "compound_count)"}),
        withFillTargets(hetDownregulatesCdG(),
                        {"Compound(het_upregulates_cug_downregulates_cdg_from_"
                         "compound_count)"})},
       dropProperties(
           {{"Compound",
             "het_upregulates_cug_downregulates_cdg_from_compound_count"}})},
      {"hetionet_3-18-CuGuCtD",
       {"MATCH (c:Compound) RETURN c.id, "
        "c.het_upregulates_cug_upregulates_cug_from_compound_count"},
       {withFillTargets(hetUpregulatesCuG(),
                        {"Compound(het_upregulates_cug_upregulates_cug_from_"
                         "compound_count)"})},
       dropProperties(
           {{"Compound",
             "het_upregulates_cug_upregulates_cug_from_compound_count"}})},
      {"hetionet_4-01-CbGiGiGaD",
       {"MATCH (g:Gene) RETURN g.id, "
        "g.het_binds_cbg_interacts_gig_from_compound_count"},
       {withFillTargets(
            hetBindsCbG(),
            {"Gene(het_binds_cbg_interacts_gig_from_compound_count)"}),
        withFillTargets(
            hetInteractsGiG(),
            {"Gene(het_binds_cbg_interacts_gig_from_compound_count)"})},
       dropProperties(
           {{"Gene", "het_binds_cbg_interacts_gig_from_compound_count"}})},
      {"hetionet_4-02-CbGpBPpGaD",
       {"MATCH (bp:BiologicalProcess) RETURN bp.id, "
        "bp.het_binds_cbg_participates_gpbp_from_compound_count"},
       {withFillTargets(hetBindsCbG(),
                        {"BiologicalProcess(het_binds_cbg_participates_gpbp_"
                         "from_compound_count)"}),
        withFillTargets(hetParticipatesGpBP(),
                        {"BiologicalProcess(het_binds_cbg_participates_gpbp_"
                         "from_compound_count)"})},
       dropProperties(
           {{"BiologicalProcess",
             "het_binds_cbg_participates_gpbp_from_compound_count"}})},
      {"hetionet_4-03-CbGpPWpGaD",
       {"MATCH (pw:Pathway) RETURN pw.id, "
        "pw.het_binds_cbg_participates_gppw_from_compound_count"},
       {withFillTargets(
            hetBindsCbG(),
            {"Pathway(het_binds_cbg_participates_gppw_from_compound_count)"}),
        withFillTargets(
            hetParticipatesGpPW(),
            {"Pathway(het_binds_cbg_participates_gppw_from_compound_count)"})},
       dropProperties(
           {{"Pathway",
             "het_binds_cbg_participates_gppw_from_compound_count"}})},
  };
  return specs;
}

}  // namespace inc_test
