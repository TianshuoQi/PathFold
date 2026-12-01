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
#include "bi_test_common.h"

#include <algorithm>
#include <cctype>
#include <cstdlib>
#include <fstream>
#include <iostream>
#include <map>
#include <random>
#include <set>
#include <sstream>
#include <utility>

namespace bi_test {
namespace {

EdgeVariant edge(std::string source, std::string label, std::string destination,
                 std::vector<std::string> properties = {},
                 std::map<std::string, std::string> property_defaults = {}) {
  return {std::move(source), std::move(label), std::move(destination),
          std::move(properties), std::move(property_defaults)};
}

EdgeGroup group(std::string name, std::vector<EdgeVariant> variants) {
  return {std::move(name), std::move(variants), {}};
}

EdgeGroup withFillTargets(EdgeGroup edge_group,
                          std::vector<std::string> fill_targets) {
  edge_group.fill_targets = std::move(fill_targets);
  return edge_group;
}

EdgeGroup locatedIn() {
  return group("ISLOCATEDIN",
               {edge("PERSON", "ISLOCATEDIN", "PLACE", {"creationDate"})});
}

EdgeGroup isPartOf() {
  return group("ISPARTOF", {edge("PLACE", "ISPARTOF", "PLACE")});
}

EdgeGroup replyOf() {
  return group("REPLYOF",
               {edge("COMMENT", "REPLYOF", "COMMENT", {"creationDate"}),
                edge("COMMENT", "REPLYOF", "POST", {"creationDate"})});
}

EdgeGroup icReplyOf() {
  return group("REPLYOF", {edge("COMMENT", "REPLYOF", "COMMENT"),
                           edge("COMMENT", "REPLYOF", "POST")});
}

EdgeGroup likes() {
  return group("LIKES", {edge("PERSON", "LIKES", "COMMENT", {"creationDate"}),
                         edge("PERSON", "LIKES", "POST", {"creationDate"})});
}

EdgeGroup icKnows() {
  return group("KNOWS",
               {edge("PERSON", "KNOWS", "PERSON", {"creationDate"},
                     {{"ic14_weight_v2", "0"}})});
}

EdgeGroup hasCreator() {
  return group("HASCREATOR",
               {edge("COMMENT", "HASCREATOR", "PERSON", {"creationDate"}),
                edge("POST", "HASCREATOR", "PERSON", {"creationDate"})});
}

EdgeGroup containerOf() {
  return group("CONTAINEROF",
               {edge("FORUM", "CONTAINEROF", "POST", {"creationDate"})});
}

EdgeGroup icContainerOf() {
  return group("CONTAINEROF", {edge("FORUM", "CONTAINEROF", "POST")});
}

EdgeGroup icHasMember() {
  return group("HASMEMBER",
               {edge("FORUM", "HASMEMBER", "PERSON", {"joinDate"},
                     {{"postCount", "0"}})});
}

EdgeGroup studyAt() {
  return group("STUDYAT", {edge("PERSON", "STUDYAT", "ORGANISATION",
                                {"classYear", "creationDate"})});
}

EdgeGroup lsqbPersonIsLocatedInCity() {
  return group("Person_isLocatedIn_City",
               {edge("Person", "Person_isLocatedIn_City", "City")});
}

EdgeGroup lsqbCityIsPartOfCountry() {
  return group("City_isPartOf_Country",
               {edge("City", "City_isPartOf_Country", "Country")});
}

EdgeGroup lsqbCommentHasCreatorPerson() {
  return group("Comment_hasCreator_Person",
               {edge("Comment", "Comment_hasCreator_Person", "Person")});
}

EdgeGroup lsqbCommentReplyOfPost() {
  return group("Comment_replyOf_Post",
               {edge("Comment", "Comment_replyOf_Post", "Post")});
}

EdgeGroup lsqbPostHasCreatorPerson() {
  return group("Post_hasCreator_Person",
               {edge("Post", "Post_hasCreator_Person", "Person")});
}

EdgeGroup lsqbPersonLikesPost() {
  return group("Person_likes_Post",
               {edge("Person", "Person_likes_Post", "Post")});
}

EdgeGroup lsqbPersonLikesComment() {
  return group("Person_likes_Comment",
               {edge("Person", "Person_likes_Comment", "Comment")});
}

EdgeGroup lsqbCommentReplyOfComment() {
  return group("Comment_replyOf_Comment",
               {edge("Comment", "Comment_replyOf_Comment", "Comment")});
}

EdgeGroup finbenchPersonInvestCompany() {
  return group("PersonInvestCompany",
               {edge("Person", "PersonInvestCompany", "Company",
                     {"ratio", "timestamp"})});
}

EdgeGroup finbenchPersonGuaranteePerson() {
  return group("PersonGuaranteePerson",
               {edge("Person", "PersonGuaranteePerson", "Person",
                     {"timestamp"}, {{"relation", ""}})});
}

EdgeGroup finbenchPersonApplyLoan() {
  return group("PersonApplyLoan",
               {edge("Person", "PersonApplyLoan", "Loan", {"timestamp"},
                     {{"org", ""}})});
}

EdgeGroup finbenchAccountTransferAccount() {
  return group("AccountTransferAccount",
               {edge("Account", "AccountTransferAccount", "Account",
                     {"amount", "timestamp", "orderNum"},
                     {{"comment", ""}, {"payType", ""}, {"goodsType", ""}})});
}

EdgeGroup finbenchAccountWithdrawAccount() {
  return group("AccountWithdrawAccount",
               {edge("Account", "AccountWithdrawAccount", "Account",
                     {"amount", "timestamp"})});
}

EdgeGroup finbenchLoanDepositAccount() {
  return group("LoanDepositAccount",
               {edge("Loan", "LoanDepositAccount", "Account",
                     {"amount", "timestamp"})});
}

EdgeGroup finbenchAccountRepayLoan() {
  return group("AccountRepayLoan",
               {edge("Account", "AccountRepayLoan", "Loan",
                     {"amount", "timestamp"})});
}

EdgeGroup hetBindsCbG() {
  return group("BINDS_CbG", {edge("Compound", "BINDS_CbG", "Gene")});
}

EdgeGroup hetExpressesAeG() {
  return group("EXPRESSES_AeG", {edge("Anatomy", "EXPRESSES_AeG", "Gene")});
}

EdgeGroup hetInteractsGiG() {
  return group("INTERACTS_GiG", {edge("Gene", "INTERACTS_GiG", "Gene")});
}

EdgeGroup hetCausesCcSE() {
  return group("CAUSES_CcSE", {edge("Compound", "CAUSES_CcSE", "SideEffect")});
}

EdgeGroup hetDownregulatesCdG() {
  return group("DOWNREGULATES_CdG",
               {edge("Compound", "DOWNREGULATES_CdG", "Gene")});
}

EdgeGroup hetUpregulatesCuG() {
  return group("UPREGULATES_CuG",
               {edge("Compound", "UPREGULATES_CuG", "Gene")});
}

EdgeGroup hetIncludesPCiC() {
  return group("INCLUDES_PCiC",
               {edge("PharmacologicClass", "INCLUDES_PCiC", "Compound")});
}

EdgeGroup hetResemblesCrC() {
  return group("RESEMBLES_CrC", {edge("Compound", "RESEMBLES_CrC", "Compound")});
}

EdgeGroup hetTreatsCtD() {
  return group("TREATS_CtD", {edge("Compound", "TREATS_CtD", "Disease")});
}

EdgeGroup hetDownregulatesDdG() {
  return group("DOWNREGULATES_DdG",
               {edge("Disease", "DOWNREGULATES_DdG", "Gene")});
}

EdgeGroup hetLocalizesDlA() {
  return group("LOCALIZES_DlA", {edge("Disease", "LOCALIZES_DlA", "Anatomy")});
}

EdgeGroup hetPresentsDpS() {
  return group("PRESENTS_DpS", {edge("Disease", "PRESENTS_DpS", "Symptom")});
}

EdgeGroup hetUpregulatesDuG() {
  return group("UPREGULATES_DuG", {edge("Disease", "UPREGULATES_DuG", "Gene")});
}

EdgeGroup hetParticipatesGpBP() {
  return group("PARTICIPATES_GpBP",
               {edge("Gene", "PARTICIPATES_GpBP", "BiologicalProcess")});
}

EdgeGroup hetParticipatesGpPW() {
  return group("PARTICIPATES_GpPW",
               {edge("Gene", "PARTICIPATES_GpPW", "Pathway")});
}

std::vector<std::string> dropProperties(
    const std::vector<std::pair<std::string, std::string>>& columns) {
  std::vector<std::string> cleanup;
  cleanup.reserve(columns.size());
  for (const auto& [table, column] : columns)
    cleanup.push_back("ALTER TABLE " + table + " DROP IF EXISTS " + column);
  return cleanup;
}

std::vector<std::string> dropTables(std::vector<std::string> tables) {
  std::vector<std::string> cleanup;
  cleanup.reserve(tables.size());
  for (const auto& table : tables)
    cleanup.push_back("DROP TABLE IF EXISTS " + table);
  return cleanup;
}

std::vector<IndexSpec> makeSpecs() {
  const std::vector<std::string> country_snapshot = {
      "MATCH (p:PERSON) RETURN p.id, p.countryName"};
  const std::vector<std::string> root_post_snapshot = {
      "MATCH (m:COMMENT)-[:ROOT_POST]->(p:POST) RETURN m.id, p.id",
      "MATCH (m:POST)-[:ROOT_POST]->(p:POST) RETURN m.id, p.id"};

  std::vector<IndexSpec> specs = {
      {"bi3",
       {"MATCH (p:PERSON) RETURN p.id, p.countryName",
        "MATCH (m:COMMENT)-[:ROOT_POST]->(p:POST) RETURN m.id, p.id",
        "MATCH (m:POST)-[:ROOT_POST]->(p:POST) RETURN m.id, p.id"},
       {withFillTargets(locatedIn(), {"PERSON(countryName)"}),
        withFillTargets(isPartOf(), {"PERSON(countryName)"}),
        withFillTargets(replyOf(), {"ROOT_POST()"})}},
      {"bi4",
       {"MATCH (f:FORUM)-[e:BI4_MESSAGE_COUNT]->(p:PERSON) "
        "RETURN f.id, p.id, e.messageCount",
        "MATCH (f:FORUM) RETURN f.id, f.bi4MaxCountryMemberCount"},
       {withFillTargets(containerOf(), {"BI4_MESSAGE_COUNT()"}),
        withFillTargets(replyOf(), {"BI4_MESSAGE_COUNT()"}),
        withFillTargets(hasCreator(), {"BI4_MESSAGE_COUNT()"})}},
      {"bi5",
       {"MATCH (m:COMMENT) RETURN m.id, m.likeCount, m.replyCount",
        "MATCH (m:POST) RETURN m.id, m.likeCount, m.replyCount"},
       {withFillTargets(likes(), {"COMMENT(likeCount)", "POST(likeCount)"}),
        withFillTargets(replyOf(),
                        {"COMMENT(replyCount)", "POST(replyCount)"})}},
      {"bi6",
       {"MATCH (p:PERSON) RETURN p.id, p.likeCount"},
       {withFillTargets(likes(), {"PERSON(likeCount)"}),
        withFillTargets(hasCreator(), {"PERSON(likeCount)"})}},
      {"bi9",
       root_post_snapshot,
       {withFillTargets(replyOf(), {"ROOT_POST()"})}},
      {"bi10",
       country_snapshot,
       {withFillTargets(locatedIn(), {"PERSON(countryName)"}),
        withFillTargets(isPartOf(), {"PERSON(countryName)"})}},
      {"bi11",
       country_snapshot,
       {withFillTargets(locatedIn(), {"PERSON(countryName)"}),
        withFillTargets(isPartOf(), {"PERSON(countryName)"})}},
      {"bi13",
       {"MATCH (p:PERSON) RETURN p.id, p.bi13MessageCount"},
       {withFillTargets(hasCreator(), {"PERSON(bi13MessageCount)"})}},
      {"bi14",
       {"MATCH (a:PERSON)-[e:KNOWS]->(b:PERSON) RETURN a.id, b.id, "
        "e.bi14_case1_fwd, e.bi14_case1_rev, e.bi14_case2_fwd, "
        "e.bi14_case2_rev, e.bi14_case3_fwd, e.bi14_case3_rev, "
        "e.bi14_case4_fwd, e.bi14_case4_rev"},
       {withFillTargets(hasCreator(),
                        {"KNOWS(bi14_case1_fwd)", "KNOWS(bi14_case1_rev)",
                         "KNOWS(bi14_case2_fwd)", "KNOWS(bi14_case2_rev)",
                         "KNOWS(bi14_case3_fwd)", "KNOWS(bi14_case3_rev)",
                         "KNOWS(bi14_case4_fwd)", "KNOWS(bi14_case4_rev)"}),
        withFillTargets(replyOf(),
                        {"KNOWS(bi14_case1_fwd)", "KNOWS(bi14_case1_rev)",
                         "KNOWS(bi14_case2_fwd)", "KNOWS(bi14_case2_rev)"}),
        withFillTargets(likes(),
                        {"KNOWS(bi14_case3_fwd)", "KNOWS(bi14_case3_rev)",
                         "KNOWS(bi14_case4_fwd)", "KNOWS(bi14_case4_rev)"})}},
      {"bi15a",
       {"MATCH (a:PERSON)-[e:KNOWS]->(b:PERSON) "
        "RETURN a.id, b.id, e.weight",
        "MATCH (m:COMMENT)-[:ROOT_POST]->(p:POST) RETURN m.id, p.id",
        "MATCH (m:POST)-[:ROOT_POST]->(p:POST) RETURN m.id, p.id"},
       {withFillTargets(hasCreator(), {"KNOWS(weight)"}),
        withFillTargets(replyOf(), {"ROOT_POST()", "KNOWS(weight)"}),
        withFillTargets(containerOf(), {"KNOWS(weight)"})}},
      {"bi17",
       root_post_snapshot,
       {withFillTargets(replyOf(), {"ROOT_POST()"})}},
      {"bi19a",
       {"MATCH (a:PERSON)-[e:KNOWS]->(b:PERSON) "
        "RETURN a.id, b.id, e.weight_bi19"},
       {withFillTargets(hasCreator(), {"KNOWS(weight_bi19)"}),
        withFillTargets(replyOf(), {"KNOWS(weight_bi19)"})}},
      {"bi20",
       {"MATCH (a:PERSON)-[e:KNOWS]->(b:PERSON) "
        "RETURN a.id, b.id, e.bi20_weight"},
       {withFillTargets(studyAt(), {"KNOWS(bi20_weight)"})}},
      {"ic_ic5",
       {"MATCH (f:FORUM)-[e:HASMEMBER]->(p:PERSON) "
        "RETURN f.id, p.id, e.postCount"},
       {withFillTargets(hasCreator(), {"HASMEMBER(postCount)"}),
        withFillTargets(icContainerOf(), {"HASMEMBER(postCount)"}),
        withFillTargets(icHasMember(), {"HASMEMBER(postCount)"})},
       {"ALTER TABLE HASMEMBER DROP IF EXISTS postCount"}},
      {"ic_ic14",
       {"MATCH (a:PERSON)-[e:KNOWS]->(b:PERSON) "
        "RETURN a.id, b.id, e.ic14_weight_v2"},
       {withFillTargets(icKnows(), {"KNOWS(ic14_weight_v2)"}),
        withFillTargets(hasCreator(), {"KNOWS(ic14_weight_v2)"}),
        withFillTargets(icReplyOf(), {"KNOWS(ic14_weight_v2)"})},
       {"ALTER TABLE KNOWS DROP IF EXISTS ic14_weight_v2"}},
      {"lsqb_q1",
       {"MATCH (p:Person) RETURN p.id, p.countryId"},
       {withFillTargets(lsqbPersonIsLocatedInCity(), {"Person(countryId)"}),
        withFillTargets(lsqbCityIsPartOfCountry(), {"Person(countryId)"})}},
      {"lsqb_q2",
       {"MATCH (a:Person)-[e:Person_knows_Person]->(b:Person) "
        "RETURN a.id, b.id, e.q2_cnt_fwd, e.q2_cnt_rev"},
       {withFillTargets(lsqbCommentHasCreatorPerson(),
                        {"Person_knows_Person(q2_cnt_fwd)",
                         "Person_knows_Person(q2_cnt_rev)"}),
        withFillTargets(lsqbCommentReplyOfPost(),
                        {"Person_knows_Person(q2_cnt_fwd)",
                         "Person_knows_Person(q2_cnt_rev)"}),
        withFillTargets(lsqbPostHasCreatorPerson(),
                        {"Person_knows_Person(q2_cnt_fwd)",
                         "Person_knows_Person(q2_cnt_rev)"})}},
      {"lsqb_q3",
       {"MATCH (p:Person) RETURN p.id, p.countryId"},
       {withFillTargets(lsqbPersonIsLocatedInCity(), {"Person(countryId)"}),
        withFillTargets(lsqbCityIsPartOfCountry(), {"Person(countryId)"})}},
      {"lsqb_q4",
       {"MATCH (p:Post) RETURN p.id, p.q4_msg_cnt",
        "MATCH (c:Comment) RETURN c.id, c.q4_msg_cnt"},
       {withFillTargets(lsqbPersonLikesPost(), {"Post(q4_msg_cnt)"}),
        withFillTargets(lsqbCommentReplyOfPost(), {"Post(q4_msg_cnt)"}),
        withFillTargets(lsqbPersonLikesComment(), {"Comment(q4_msg_cnt)"}),
        withFillTargets(lsqbCommentReplyOfComment(), {"Comment(q4_msg_cnt)"})}},
      {"lsqb_q7",
       {"MATCH (p:Post) RETURN p.id, p.q7_like_cnt, p.q7_reply_count",
        "MATCH (c:Comment) RETURN c.id, c.q7_like_cnt, c.q7_reply_count"},
       {withFillTargets(lsqbPersonLikesPost(), {"Post(q7_like_cnt)"}),
        withFillTargets(lsqbCommentReplyOfPost(), {"Post(q7_reply_count)"}),
        withFillTargets(lsqbPersonLikesComment(), {"Comment(q7_like_cnt)"}),
        withFillTargets(lsqbCommentReplyOfComment(),
                        {"Comment(q7_reply_count)"})}},
      {"finbench_tcr6",
       {"MATCH (a:Account) RETURN a.id, a.tcr6TransferInCount, "
        "a.tcr6TransferInSum"},
       {withFillTargets(finbenchAccountTransferAccount(),
                        {"Account(tcr6TransferInCount,tcr6TransferInSum)"})},
       dropProperties({{"Account", "tcr6TransferInCount"},
                       {"Account", "tcr6TransferInSum"}})},
      {"finbench_tcr7",
       {"MATCH (a:Account) RETURN a.id, a.tcr7InCount, a.tcr7InAmount, "
        "a.tcr7OutCount, a.tcr7OutAmount"},
       {withFillTargets(finbenchAccountTransferAccount(),
                        {"Account(tcr7InCount,tcr7InAmount)",
                         "Account(tcr7OutCount,tcr7OutAmount)"}),
        withFillTargets(finbenchAccountWithdrawAccount(),
                        {"Account(tcr7InCount,tcr7InAmount)",
                         "Account(tcr7OutCount,tcr7OutAmount)"})},
       dropProperties({{"Account", "tcr7InCount"},
                       {"Account", "tcr7InAmount"},
                       {"Account", "tcr7OutCount"},
                       {"Account", "tcr7OutAmount"}})},
      {"finbench_tcr9",
       {"MATCH (a:Account) RETURN a.id, a.tcr9DepositAmount, "
        "a.tcr9RepayAmount, a.tcr9LoanPairCount, a.tcr9TransferInAmount, "
        "a.tcr9TransferInCount, a.tcr9TransferOutAmount, "
        "a.tcr9TransferOutCount"},
       {withFillTargets(finbenchLoanDepositAccount(),
                        {"Account(tcr9DepositAmount,tcr9RepayAmount,"
                         "tcr9LoanPairCount)"}),
        withFillTargets(finbenchAccountRepayLoan(),
                        {"Account(tcr9DepositAmount,tcr9RepayAmount,"
                         "tcr9LoanPairCount)"}),
        withFillTargets(finbenchAccountTransferAccount(),
                        {"Account(tcr9TransferInAmount,tcr9TransferInCount)",
                         "Account(tcr9TransferOutAmount,tcr9TransferOutCount)"})},
       dropProperties({{"Account", "tcr9DepositAmount"},
                       {"Account", "tcr9RepayAmount"},
                       {"Account", "tcr9LoanPairCount"},
                       {"Account", "tcr9TransferInAmount"},
                       {"Account", "tcr9TransferInCount"},
                       {"Account", "tcr9TransferOutAmount"},
                       {"Account", "tcr9TransferOutCount"}})},
      {"finbench_tcr10",
       {"MATCH (p:Person) RETURN p.id, p.tcr10InvestCompanyCount"},
       {withFillTargets(finbenchPersonInvestCompany(),
                        {"Person(tcr10InvestCompanyCount)"})},
       dropProperties({{"Person", "tcr10InvestCompanyCount"}})},
      {"finbench_tcr11",
       {"MATCH (p:Person) RETURN p.id, p.tcr11LoanAmount, p.tcr11LoanCount"},
       {withFillTargets(finbenchPersonGuaranteePerson(),
                        {"Person(tcr11LoanAmount,tcr11LoanCount)"}),
        withFillTargets(finbenchPersonApplyLoan(),
                        {"Person(tcr11LoanAmount,tcr11LoanCount)"})},
       dropProperties({{"Person", "tcr11LoanAmount"},
                       {"Person", "tcr11LoanCount"},
                       {"Company", "tcr11InvestAmount"}})},
      {"finbench_tcr12",
       {"MATCH (p:Person) RETURN p.id, p.loanAmount, p.loanCount"},
       {withFillTargets(finbenchPersonApplyLoan(),
                        {"Person(loanAmount,loanCount)"})},
       dropProperties({{"Person", "loanAmount"}, {"Person", "loanCount"}})},
      {"finbench_tcr13",
       {"MATCH (a:Account)-[e:FINBENCH_TCR13_TRANSFER_AGG]->(b:Account) "
        "RETURN a.id, b.id, e.transferAmount"},
       {withFillTargets(finbenchAccountTransferAccount(),
                        {"FINBENCH_TCR13_TRANSFER_AGG()"})},
       dropTables({"FINBENCH_TCR13_TRANSFER_AGG"})},
      {"hetionet_3-01-CbGbCtD",
       {"MATCH (c:Compound) RETURN c.id, "
        "c.het_binds_cbg_binds_cbg_from_compound_count"},
       {withFillTargets(hetBindsCbG(),
                        {"Compound(het_binds_cbg_binds_cbg_from_compound_count)"})},
       dropProperties({{"Compound",
                        "het_binds_cbg_binds_cbg_from_compound_count"}})},
      {"hetionet_3-02-CbGeAlD",
       {"MATCH (a:Anatomy) RETURN a.id, "
        "a.het_binds_cbg_expresses_aeg_from_compound_count"},
       {withFillTargets(hetBindsCbG(),
                        {"Anatomy(het_binds_cbg_expresses_aeg_from_compound_count)"}),
        withFillTargets(hetExpressesAeG(),
                        {"Anatomy(het_binds_cbg_expresses_aeg_from_compound_count)"})},
       dropProperties({{"Anatomy",
                        "het_binds_cbg_expresses_aeg_from_compound_count"}})},
      {"hetionet_3-03-CbGiGaD",
       {"MATCH (g:Gene) RETURN g.id, "
        "g.het_binds_cbg_interacts_gig_from_compound_count"},
       {withFillTargets(hetBindsCbG(),
                        {"Gene(het_binds_cbg_interacts_gig_from_compound_count)"}),
        withFillTargets(hetInteractsGiG(),
                        {"Gene(het_binds_cbg_interacts_gig_from_compound_count)"})},
       dropProperties({{"Gene",
                        "het_binds_cbg_interacts_gig_from_compound_count"}})},
      {"hetionet_3-04-CcSEcCtD",
       {"MATCH (c:Compound) RETURN c.id, "
        "c.het_causes_ccse_causes_ccse_from_compound_count"},
       {withFillTargets(hetCausesCcSE(),
                        {"Compound(het_causes_ccse_causes_ccse_from_compound_count)"})},
       dropProperties({{"Compound",
                        "het_causes_ccse_causes_ccse_from_compound_count"}})},
      {"hetionet_3-05-CdGdCtD",
       {"MATCH (c:Compound) RETURN c.id, "
        "c.het_downregulates_cdg_downregulates_cdg_from_compound_count"},
       {withFillTargets(hetDownregulatesCdG(),
                        {"Compound(het_downregulates_cdg_downregulates_cdg_from_compound_count)"})},
       dropProperties({{"Compound",
                        "het_downregulates_cdg_downregulates_cdg_from_compound_count"}})},
      {"hetionet_3-06-CdGuCtD",
       {"MATCH (c:Compound) RETURN c.id, "
        "c.het_downregulates_cdg_upregulates_cug_from_compound_count"},
       {withFillTargets(hetDownregulatesCdG(),
                        {"Compound(het_downregulates_cdg_upregulates_cug_from_compound_count)"}),
        withFillTargets(hetUpregulatesCuG(),
                        {"Compound(het_downregulates_cdg_upregulates_cug_from_compound_count)"})},
       dropProperties({{"Compound",
                        "het_downregulates_cdg_upregulates_cug_from_compound_count"}})},
      {"hetionet_3-07-CiPCiCtD",
       {"MATCH (c:Compound) RETURN c.id, "
        "c.het_includes_pcic_includes_pcic_from_compound_count"},
       {withFillTargets(hetIncludesPCiC(),
                        {"Compound(het_includes_pcic_includes_pcic_from_compound_count)"})},
       dropProperties({{"Compound",
                        "het_includes_pcic_includes_pcic_from_compound_count"}})},
      {"hetionet_3-09-CrCrCtD",
       {"MATCH (c:Compound) RETURN c.id, "
        "c.het_resembles_crc_resembles_crc_from_compound_count"},
       {withFillTargets(hetResemblesCrC(),
                        {"Compound(het_resembles_crc_resembles_crc_from_compound_count)"})},
       dropProperties({{"Compound",
                        "het_resembles_crc_resembles_crc_from_compound_count"}})},
      {"hetionet_3-10-CrCbGaD",
       {"MATCH (g:Gene) RETURN g.id, "
        "g.het_resembles_crc_binds_cbg_from_compound_count"},
       {withFillTargets(hetResemblesCrC(),
                        {"Gene(het_resembles_crc_binds_cbg_from_compound_count)"}),
        withFillTargets(hetBindsCbG(),
                        {"Gene(het_resembles_crc_binds_cbg_from_compound_count)"})},
       dropProperties({{"Gene",
                        "het_resembles_crc_binds_cbg_from_compound_count"}})},
      {"hetionet_3-11-CtDdGdD",
       {"MATCH (g:Gene) RETURN g.id, "
        "g.het_treats_ctd_downregulates_ddg_from_compound_count"},
       {withFillTargets(hetTreatsCtD(),
                        {"Gene(het_treats_ctd_downregulates_ddg_from_compound_count)"}),
        withFillTargets(hetDownregulatesDdG(),
                        {"Gene(het_treats_ctd_downregulates_ddg_from_compound_count)"})},
       dropProperties({{"Gene",
                        "het_treats_ctd_downregulates_ddg_from_compound_count"}})},
      {"hetionet_3-12-CtDdGuD",
       {"MATCH (g:Gene) RETURN g.id, "
        "g.het_treats_ctd_downregulates_ddg_from_compound_count"},
       {withFillTargets(hetTreatsCtD(),
                        {"Gene(het_treats_ctd_downregulates_ddg_from_compound_count)"}),
        withFillTargets(hetDownregulatesDdG(),
                        {"Gene(het_treats_ctd_downregulates_ddg_from_compound_count)"})},
       dropProperties({{"Gene",
                        "het_treats_ctd_downregulates_ddg_from_compound_count"}})},
      {"hetionet_3-13-CtDlAlD",
       {"MATCH (a:Anatomy) RETURN a.id, "
        "a.het_treats_ctd_localizes_dla_from_compound_count"},
       {withFillTargets(hetTreatsCtD(),
                        {"Anatomy(het_treats_ctd_localizes_dla_from_compound_count)"}),
        withFillTargets(hetLocalizesDlA(),
                        {"Anatomy(het_treats_ctd_localizes_dla_from_compound_count)"})},
       dropProperties({{"Anatomy",
                        "het_treats_ctd_localizes_dla_from_compound_count"}})},
      {"hetionet_3-14-CtDpSpD",
       {"MATCH (s:Symptom) RETURN s.id, "
        "s.het_treats_ctd_presents_dps_from_compound_count"},
       {withFillTargets(hetTreatsCtD(),
                        {"Symptom(het_treats_ctd_presents_dps_from_compound_count)"}),
        withFillTargets(hetPresentsDpS(),
                        {"Symptom(het_treats_ctd_presents_dps_from_compound_count)"})},
       dropProperties({{"Symptom",
                        "het_treats_ctd_presents_dps_from_compound_count"}})},
      {"hetionet_3-16-CtDuGuD",
       {"MATCH (g:Gene) RETURN g.id, "
        "g.het_treats_ctd_upregulates_dug_from_compound_count"},
       {withFillTargets(hetTreatsCtD(),
                        {"Gene(het_treats_ctd_upregulates_dug_from_compound_count)"}),
        withFillTargets(hetUpregulatesDuG(),
                        {"Gene(het_treats_ctd_upregulates_dug_from_compound_count)"})},
       dropProperties({{"Gene",
                        "het_treats_ctd_upregulates_dug_from_compound_count"}})},
      {"hetionet_3-17-CuGdCtD",
       {"MATCH (c:Compound) RETURN c.id, "
        "c.het_upregulates_cug_downregulates_cdg_from_compound_count"},
       {withFillTargets(hetUpregulatesCuG(),
                        {"Compound(het_upregulates_cug_downregulates_cdg_from_compound_count)"}),
        withFillTargets(hetDownregulatesCdG(),
                        {"Compound(het_upregulates_cug_downregulates_cdg_from_compound_count)"})},
       dropProperties({{"Compound",
                        "het_upregulates_cug_downregulates_cdg_from_compound_count"}})},
      {"hetionet_3-18-CuGuCtD",
       {"MATCH (c:Compound) RETURN c.id, "
        "c.het_upregulates_cug_upregulates_cug_from_compound_count"},
       {withFillTargets(hetUpregulatesCuG(),
                        {"Compound(het_upregulates_cug_upregulates_cug_from_compound_count)"})},
       dropProperties({{"Compound",
                        "het_upregulates_cug_upregulates_cug_from_compound_count"}})},
      {"hetionet_4-01-CbGiGiGaD",
       {"MATCH (g:Gene) RETURN g.id, "
        "g.het_binds_cbg_interacts_gig_from_compound_count"},
       {withFillTargets(hetBindsCbG(),
                        {"Gene(het_binds_cbg_interacts_gig_from_compound_count)"}),
        withFillTargets(hetInteractsGiG(),
                        {"Gene(het_binds_cbg_interacts_gig_from_compound_count)"})},
       dropProperties({{"Gene",
                        "het_binds_cbg_interacts_gig_from_compound_count"}})},
      {"hetionet_4-02-CbGpBPpGaD",
       {"MATCH (bp:BiologicalProcess) RETURN bp.id, "
        "bp.het_binds_cbg_participates_gpbp_from_compound_count"},
       {withFillTargets(hetBindsCbG(),
                        {"BiologicalProcess(het_binds_cbg_participates_gpbp_from_compound_count)"}),
        withFillTargets(hetParticipatesGpBP(),
                        {"BiologicalProcess(het_binds_cbg_participates_gpbp_from_compound_count)"})},
       dropProperties({{"BiologicalProcess",
                        "het_binds_cbg_participates_gpbp_from_compound_count"}})},
      {"hetionet_4-03-CbGpPWpGaD",
       {"MATCH (pw:Pathway) RETURN pw.id, "
        "pw.het_binds_cbg_participates_gppw_from_compound_count"},
       {withFillTargets(hetBindsCbG(),
                        {"Pathway(het_binds_cbg_participates_gppw_from_compound_count)"}),
        withFillTargets(hetParticipatesGpPW(),
                        {"Pathway(het_binds_cbg_participates_gppw_from_compound_count)"})},
       dropProperties({{"Pathway",
                        "het_binds_cbg_participates_gppw_from_compound_count"}})},
  };
  // Keep the old executable name, but run the current BI14 definition.
  auto bi14 = *std::find_if(specs.begin(), specs.end(), [](const auto& spec) {
    return spec.name == "bi14";
  });
  bi14.name = "bi14a";
  specs.push_back(std::move(bi14));
  return specs;
}

bool splitStatements(const std::string& text,
                     std::vector<std::string>& statements) {
  std::string current;
  char quote = 0;
  bool line_comment = false, block_comment = false;
  for (size_t i = 0; i < text.size(); ++i) {
    const char c = text[i];
    const char next = i + 1 < text.size() ? text[i + 1] : '\0';
    if (line_comment) {
      if (c == '\n') {
        line_comment = false;
        current += '\n';
      }
      continue;
    }
    if (block_comment) {
      if (c == '*' && next == '/') {
        block_comment = false;
        ++i;
      }
      continue;
    }
    if (quote != 0) {
      current += c;
      if (c == '\\' && next != '\0') {
        current += text[++i];
      } else if (c == quote) {
        if (next == quote)
          current += text[++i];
        else
          quote = 0;
      }
      continue;
    }
    if (c == '/' && (next == '/' || next == '*')) {
      line_comment = next == '/';
      block_comment = next == '*';
      current += ' ';
      ++i;
      continue;
    }
    if (c == '\'' || c == '"' || c == '`')
      quote = c;
    if (c == ';') {
      if (current.find_first_not_of(" \t\r\n") != std::string::npos) {
        statements.push_back(current);
      }
      current.clear();
    } else {
      current.push_back(c);
    }
  }
  if (quote != 0 || block_comment) {
    std::cerr << "Unterminated quote or comment in index script" << std::endl;
    return false;
  }
  if (current.find_first_not_of(" \t\r\n") != std::string::npos) {
    statements.push_back(current);
  }
  return true;
}

std::string canonicalFillTarget(std::string target) {
  target.erase(std::remove_if(target.begin(), target.end(),
                              [](unsigned char c) { return std::isspace(c); }),
               target.end());
  std::transform(target.begin(), target.end(), target.begin(),
                 [](unsigned char c) { return std::toupper(c); });
  return target;
}

std::string fillTarget(const std::string& statement) {
  std::istringstream input(statement);
  std::string keyword;
  input >> keyword;
  std::transform(keyword.begin(), keyword.end(), keyword.begin(),
                 [](unsigned char c) { return std::toupper(c); });
  if (keyword != "FILL")
    return "";
  std::string target;
  std::getline(input >> std::ws, target, ')');
  return canonicalFillTarget(target + ')');
}

bool validDate(const std::string& date) {
  if (date.size() != 10 || date[4] != '-' || date[7] != '-')
    return false;
  for (size_t i = 0; i < date.size(); ++i) {
    if (i != 4 && i != 7 && !std::isdigit(static_cast<unsigned char>(date[i])))
      return false;
  }
  const int year = std::stoi(date.substr(0, 4));
  const int month = std::stoi(date.substr(5, 2));
  const int day = std::stoi(date.substr(8, 2));
  if (year == 0 || month < 1 || month > 12)
    return false;
  const bool leap = year % 4 == 0 && (year % 100 != 0 || year % 400 == 0);
  const int days[] = {31, 28 + leap, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31};
  return day >= 1 && day <= days[month - 1];
}

bool isReferenceIndex(const std::string& name) {
  static const std::set<std::string> names = {
      "bi3", "bi4", "bi5", "bi6", "bi9", "bi13", "bi14", "bi14a", "bi17"};
  return names.count(name) != 0;
}

bool readScript(const std::filesystem::path& path, std::string& contents) {
  std::ifstream input(path);
  if (!input) {
    std::cerr << "Cannot open index definition: " << path << std::endl;
    return false;
  }
  std::ostringstream buffer;
  buffer << input.rdbuf();
  contents = buffer.str();
  return true;
}

std::vector<std::string> parseRow(const std::string& row) {
  std::vector<std::string> values;
  size_t start = 0;
  while (true) {
    const auto comma = row.find(',', start);
    auto value =
        row.substr(start, comma == std::string::npos ? comma : comma - start);
    const auto first = value.find_first_not_of(" \t");
    const auto last = value.find_last_not_of(" \t");
    value =
        first == std::string::npos ? "" : value.substr(first, last - first + 1);
    values.push_back(value);
    if (comma == std::string::npos)
      break;
    start = comma + 1;
  }
  return values;
}

neug::Property parseVertexId(const neug::Schema& schema, neug::label_t label,
                             const std::string& value) {
  const auto primary_keys = schema.get_vertex_primary_key(label);
  if (primary_keys.size() != 1) {
    throw std::runtime_error("Expected exactly one vertex primary key");
  }
  return neug::parse_property_from_string(std::get<0>(primary_keys[0]).id(),
                                          value);
}

auto advance(neug::QueryResult& result, size_t count) {
  auto it = result.begin();
  while (count-- > 0)
    ++it;
  return it;
}

bool mutate(DirectMutator& mutator, const EdgeGroup& edge_group,
            const EdgeSample& sample, bool insert) {
  bool ok = true;
  auto& graph = mutator.interface();
  for (size_t variant_index = 0; variant_index < edge_group.variants.size();
       ++variant_index) {
    const auto& variant = edge_group.variants[variant_index];
    const auto& rows = sample[variant_index];
    const auto source_label =
        graph.schema().get_vertex_label_id(variant.source_label);
    const auto destination_label =
        graph.schema().get_vertex_label_id(variant.destination_label);
    const auto edge_label =
        graph.schema().get_edge_label_id(variant.edge_label);
    const auto property_names = graph.schema().get_edge_property_names(
        variant.source_label, variant.destination_label, variant.edge_label);
    const auto property_types = graph.schema().get_edge_properties_id(
        source_label, destination_label, edge_label);
    if (rows.empty())
      continue;
    const size_t begin = 0;
    const size_t end = rows.size();
    if (insert) {
      std::vector<
          std::tuple<neug::vid_t, neug::vid_t, std::vector<neug::Property>>>
          edges;
      edges.reserve(end - begin);
      for (size_t row_index = begin; row_index < end; ++row_index) {
        const auto& row = rows[row_index].values;
        neug::vid_t source_vid = 0, destination_vid = 0;
        const auto source_id = parseVertexId(graph.schema(), source_label, row[0]);
        const auto destination_id =
            parseVertexId(graph.schema(), destination_label, row[1]);
        if (!graph.GetVertexIndex(source_label, source_id, source_vid) ||
            !graph.GetVertexIndex(destination_label, destination_id,
                                  destination_vid)) {
          std::cerr << "Cannot resolve sampled edge endpoints for "
                    << edge_group.name << std::endl;
          ok = false;
          continue;
        }
        std::vector<neug::Property> properties;
        properties.reserve(property_names.size());
        for (size_t property = 0; property < property_names.size();
             ++property) {
          const auto found =
              std::find(variant.properties.begin(), variant.properties.end(),
                        property_names[property]);
          if (found == variant.properties.end()) {
            const auto default_value =
                variant.property_defaults.find(property_names[property]);
            if (default_value == variant.property_defaults.end()) {
              if (property_names[property] == "metaedge") {
                properties.push_back(neug::parse_property_from_string(
                    property_types[property], variant.edge_label));
                continue;
              }
              std::cerr << "Missing preserved property "
                        << property_names[property] << " for "
                        << edge_group.name << std::endl;
              ok = false;
              properties.push_back(neug::Property::empty());
              continue;
            }
            properties.push_back(neug::parse_property_from_string(
                property_types[property], default_value->second));
            continue;
          }
          const auto input_index =
              2 + static_cast<size_t>(found - variant.properties.begin());
          properties.push_back(neug::parse_property_from_string(
              property_types[property], row[input_index]));
        }
        edges.emplace_back(source_vid, destination_vid, std::move(properties));
      }
      const auto status = graph.BatchAddEdges(source_label, destination_label,
                                              edge_label, edges);
      if (!status.ok()) {
        std::cerr << "Direct BatchAddEdges failed: " << status.ToString()
                  << std::endl;
        ok = false;
      }
    } else {
      std::vector<std::tuple<neug::vid_t, neug::vid_t>> edges;
      edges.reserve(end - begin);
      for (size_t row_index = begin; row_index < end; ++row_index) {
        const auto& row = rows[row_index].values;
        neug::vid_t source_vid = 0, destination_vid = 0;
        const auto source_id = parseVertexId(graph.schema(), source_label, row[0]);
        const auto destination_id =
            parseVertexId(graph.schema(), destination_label, row[1]);
        if (!graph.GetVertexIndex(source_label, source_id, source_vid) ||
            !graph.GetVertexIndex(destination_label, destination_id,
                                  destination_vid)) {
          std::cerr << "Cannot resolve sampled edge endpoints for "
                    << edge_group.name << std::endl;
          ok = false;
          continue;
        }
        edges.emplace_back(source_vid, destination_vid);
      }
      const auto status = graph.BatchDeleteEdges(
          source_label, destination_label, edge_label, edges);
      if (!status.ok()) {
        std::cerr << "Direct BatchDeleteEdges failed: " << status.ToString()
                  << std::endl;
        ok = false;
      }
    }
  }
  return ok;
}

}  // namespace

const std::vector<IndexSpec>& allIndexSpecs() {
  static const auto specs = makeSpecs();
  return specs;
}

DirectMutator::DirectMutator(neug::NeugDB& db)
    : db_(db), allocator_(neug::MemoryStrategy::kMemoryOnly, "") {
  refresh();
}

void DirectMutator::refresh() {
  interface_ = std::make_unique<neug::StorageAPUpdateInterface>(
      db_.graph(), 0, allocator_, &db_.getFillIndexRegistry());
}

const IndexSpec* findIndexSpec(const std::string& name) {
  const auto& specs = allIndexSpecs();
  const auto it =
      std::find_if(specs.begin(), specs.end(),
                   [&](const auto& spec) { return spec.name == name; });
  return it == specs.end() ? nullptr : &*it;
}

std::filesystem::path indexTestDirectory(const std::string& name) {
  const std::filesystem::path root(INC_TEST_ROOT);
  for (const auto* workload : {"ic", "lsqb", "finbench", "hetionet"}) {
    const auto prefix = std::string(workload) + "_";
    if (name.rfind(prefix, 0) == 0)
      return root / workload / name.substr(prefix.size());
  }
  return root / "bi" / name;
}

std::filesystem::path indexScriptPath(const IndexSpec& spec) {
  if (!isReferenceIndex(spec.name))
    return indexTestDirectory(spec.name) / "index.cypher";
  const char* override_root = std::getenv("BI_INDEX_ROOT");
  const auto root = override_root && *override_root
                        ? std::filesystem::path(override_root)
                        : std::filesystem::path(INC_TEST_ROOT) / "bi";
  return root / (spec.name == "bi14a" ? "bi14" : spec.name) / "index.cypher";
}

std::string bi13EndDate() {
  const char* date = std::getenv("BI13_END_DATE");
  return date ? date : "2012-01-01";
}

bool readIndexStatements(const IndexSpec& spec,
                         std::vector<std::string>& statements) {
  statements.clear();
  const auto path = indexScriptPath(spec);
  std::string contents;
  if (!readScript(path, contents) || !splitStatements(contents, statements))
    return false;
  if (spec.name == "bi13") {
    const auto date = bi13EndDate();
    if (!validDate(date)) {
      std::cerr << "BI13_END_DATE must be a valid YYYY-MM-DD date" << std::endl;
      return false;
    }
    if (!readScript(path.parent_path() / "parameter.cypher", contents))
      return false;
    const auto placeholder = contents.find("{}");
    if (placeholder == std::string::npos ||
        contents.find("{}", placeholder + 2) != std::string::npos) {
      std::cerr << "BI13 parameter.cypher must contain exactly one {} date "
                   "placeholder"
                << std::endl;
      return false;
    }
    contents.replace(placeholder, 2, date);
    if (!splitStatements(contents, statements))
      return false;
  }
  if (statements.empty()) {
    std::cerr << "Empty index definition: " << path << std::endl;
    return false;
  }
  return true;
}

bool validateIndexDefinition(const IndexSpec& spec) {
  std::vector<std::string> statements;
  if (!readIndexStatements(spec, statements))
    return false;
  // Only the reference BI definitions have a fixed target contract here.
  if (!isReferenceIndex(spec.name))
    return true;
  std::set<std::string> expected, actual;
  for (const auto& group : spec.edge_groups) {
    for (const auto& target : group.fill_targets)
      expected.insert(canonicalFillTarget(target));
  }
  for (const auto& statement : statements) {
    const auto target = fillTarget(statement);
    if (!target.empty() && !actual.insert(target).second) {
      std::cerr << "Duplicate FILL target: " << target << std::endl;
      return false;
    }
  }
  if (actual != expected) {
    std::cerr << "FILL targets do not match the maintenance specification for "
              << spec.name << "\n  Expected:";
    for (const auto& target : expected)
      std::cerr << ' ' << target;
    std::cerr << "\n  Found:";
    for (const auto& target : actual)
      std::cerr << ' ' << target;
    std::cerr << std::endl;
    return false;
  }
  return true;
}

bool execute(neug::Connection& connection, const std::string& query,
             const char* mode, double* internal_execution_seconds) {
  auto result = connection.Query(query, mode);
  if (result) {
    if (internal_execution_seconds != nullptr) {
      *internal_execution_seconds = result->execution_time_ns() / 1e9;
    }
    return true;
  }
  std::cerr << "Query failed: " << result.error().ToString() << '\n'
            << query.substr(0, 1000) << std::endl;
  return false;
}

bool setupIndex(neug::Connection& connection, const IndexSpec& spec) {
  std::vector<std::string> statements;
  if (!readIndexStatements(spec, statements))
    return false;
  for (const auto& statement : statements) {
    if (!execute(connection, statement))
      return false;
  }
  return true;
}

bool setupIndexForBenchmark(neug::Connection& connection, const IndexSpec& spec,
                            const std::vector<std::string>& fill_targets,
                            std::vector<double>&
                                fill_execution_seconds_by_target) {
  fill_execution_seconds_by_target.assign(fill_targets.size(), 0.0);
  std::vector<std::string> statements;
  if (!readIndexStatements(spec, statements))
    return false;

  std::map<std::string, size_t> expected;
  for (size_t i = 0; i < fill_targets.size(); ++i)
    expected.emplace(canonicalFillTarget(fill_targets[i]), i);
  std::set<std::string> measured;
  for (const auto& statement : statements) {
    const auto target = fillTarget(statement);
    const auto expected_target = expected.find(target);
    const bool measure = expected_target != expected.end();
    double internal_execution_seconds = 0.0;
    if (!execute(connection, statement, "update",
                 &internal_execution_seconds)) {
      return false;
    }
    if (measure) {
      if (internal_execution_seconds <= 0.0) {
        std::cerr << "Missing internal execution timing for FILL target "
                  << target << std::endl;
        return false;
      }
      fill_execution_seconds_by_target[expected_target->second] +=
          internal_execution_seconds;
      measured.insert(target);
    }
  }
  if (measured.size() != expected.size()) {
    std::cerr << "Missing benchmark FILL target(s) for " << spec.name << ':';
    for (const auto& [target, _] : expected) {
      if (measured.count(target) == 0) {
        std::cerr << ' ' << target;
      }
    }
    std::cerr << std::endl;
    return false;
  }
  return true;
}

bool cleanupIndex(neug::NeugDB& db, neug::Connection& connection,
                  const IndexSpec* spec) {
  // Indexes must be removed before their materialized columns/tables.
  auto indexes = connection.Query("CALL show_indexes() RETURN *;", "read");
  if (indexes) {
    std::vector<std::pair<std::string, std::string>> names;
    for (size_t i = 0; i < indexes->length(); ++i) {
      const auto fields = parseRow((*advance(*indexes, i)).ToString());
      if (fields.size() >= 2 && fields[1].find("fill_") != std::string::npos) {
        names.emplace_back(fields[0], fields[1]);
      }
    }
    for (const auto& [table, name] : names) {
      if (!execute(connection, "CALL drop_index('" + table + "', '" + name +
                                   "') RETURN *;")) {
        return false;
      }
    }
  }
  db.getFillIndexRegistry().Clear();

  std::vector<std::string> cleanup;
  if (spec != nullptr && !spec->cleanup_queries.empty()) {
    cleanup = spec->cleanup_queries;
  } else if (spec != nullptr) {
    if (spec->name == "bi3") {
      cleanup = {"ALTER TABLE PERSON DROP IF EXISTS countryName",
                 "DROP TABLE IF EXISTS ROOT_POST"};
    } else if (spec->name == "bi4") {
      cleanup = {"DROP TABLE IF EXISTS BI4_MESSAGE_COUNT",
                 "ALTER TABLE FORUM DROP IF EXISTS bi4MaxCountryMemberCount"};
    } else if (spec->name == "bi5") {
      cleanup = {"ALTER TABLE COMMENT DROP IF EXISTS likeCount",
                 "ALTER TABLE COMMENT DROP IF EXISTS replyCount",
                 "ALTER TABLE POST DROP IF EXISTS likeCount",
                 "ALTER TABLE POST DROP IF EXISTS replyCount"};
    } else if (spec->name == "bi6") {
      cleanup = {"ALTER TABLE PERSON DROP IF EXISTS likeCount"};
    } else if (spec->name == "bi9") {
      cleanup = {"DROP TABLE IF EXISTS ROOT_POST"};
    } else if (spec->name == "bi10" || spec->name == "bi11") {
      cleanup = {"ALTER TABLE PERSON DROP IF EXISTS countryName"};
    } else if (spec->name == "bi13") {
      cleanup = {"ALTER TABLE PERSON DROP IF EXISTS bi13MessageCount"};
    } else if (spec->name == "bi14" || spec->name == "bi14a") {
      cleanup = {"ALTER TABLE KNOWS DROP IF EXISTS bi14_case1_fwd",
                 "ALTER TABLE KNOWS DROP IF EXISTS bi14_case1_rev",
                 "ALTER TABLE KNOWS DROP IF EXISTS bi14_case2_fwd",
                 "ALTER TABLE KNOWS DROP IF EXISTS bi14_case2_rev",
                 "ALTER TABLE KNOWS DROP IF EXISTS bi14_case3_fwd",
                 "ALTER TABLE KNOWS DROP IF EXISTS bi14_case3_rev",
                 "ALTER TABLE KNOWS DROP IF EXISTS bi14_case4_fwd",
                 "ALTER TABLE KNOWS DROP IF EXISTS bi14_case4_rev"};
    } else if (spec->name == "bi15a") {
      cleanup = {"ALTER TABLE KNOWS DROP IF EXISTS weight",
                 "DROP TABLE IF EXISTS ROOT_POST"};
    } else if (spec->name == "bi17") {
      cleanup = {"DROP TABLE IF EXISTS ROOT_FORUM",
                 "DROP TABLE IF EXISTS ROOT_POST"};
    } else if (spec->name == "bi19a") {
      cleanup = {"ALTER TABLE KNOWS DROP IF EXISTS weight_bi19"};
    } else if (spec->name == "bi20") {
      cleanup = {"ALTER TABLE KNOWS DROP IF EXISTS bi20_weight"};
    } else if (spec->name == "lsqb_q1" || spec->name == "lsqb_q3") {
      cleanup = {"ALTER TABLE Person DROP IF EXISTS countryId"};
    } else if (spec->name == "lsqb_q2") {
      cleanup = {"ALTER TABLE Person_knows_Person DROP IF EXISTS q2_cnt_fwd",
                 "ALTER TABLE Person_knows_Person DROP IF EXISTS q2_cnt_rev"};
    } else if (spec->name == "lsqb_q4") {
      cleanup = {"ALTER TABLE Post DROP IF EXISTS q4_msg_cnt",
                 "ALTER TABLE Comment DROP IF EXISTS q4_msg_cnt"};
    } else if (spec->name == "lsqb_q7") {
      cleanup = {"ALTER TABLE Post DROP IF EXISTS q7_like_cnt",
                 "ALTER TABLE Post DROP IF EXISTS q7_reply_count",
                 "ALTER TABLE Comment DROP IF EXISTS q7_like_cnt",
                 "ALTER TABLE Comment DROP IF EXISTS q7_reply_count"};
    }
  }
  for (const auto& statement : cleanup) {
    if (!execute(connection, statement))
      return false;
  }
  return true;
}

std::vector<std::string> snapshot(neug::Connection& connection,
                                  const IndexSpec& spec, bool& ok) {
  std::vector<std::string> rows;
  ok = true;
  for (size_t query_index = 0; query_index < spec.snapshot_queries.size();
       ++query_index) {
    auto result = connection.Query(spec.snapshot_queries[query_index], "read");
    if (!result) {
      std::cerr << "Snapshot failed: " << result.error().ToString() << '\n'
                << spec.snapshot_queries[query_index] << std::endl;
      ok = false;
      continue;
    }
    for (size_t row = 0; row < result->length(); ++row) {
      rows.push_back(std::to_string(query_index) + ":" +
                     (*advance(*result, row)).ToString());
    }
  }
  std::sort(rows.begin(), rows.end());
  return rows;
}

bool compareSnapshots(const std::vector<std::string>& incremental,
                      const std::vector<std::string>& rebuilt,
                      const std::string& label) {
  if (incremental == rebuilt) {
    std::cout << "  " << label << ": OK (" << incremental.size() << " rows)"
              << std::endl;
    return true;
  }
  size_t only_incremental = 0, only_rebuilt = 0, shown = 0;
  size_t i = 0, j = 0;
  while (i < incremental.size() || j < rebuilt.size()) {
    if (j == rebuilt.size() ||
        (i < incremental.size() && incremental[i] < rebuilt[j])) {
      ++only_incremental;
      if (shown++ < 10)
        std::cout << "    incremental only: " << incremental[i] << '\n';
      ++i;
    } else if (i == incremental.size() || rebuilt[j] < incremental[i]) {
      ++only_rebuilt;
      if (shown++ < 10)
        std::cout << "    rebuilt only:     " << rebuilt[j] << '\n';
      ++j;
    } else {
      ++i;
      ++j;
    }
  }
  std::cout << "  " << label << ": FAIL (incremental-only=" << only_incremental
            << ", rebuilt-only=" << only_rebuilt << ')' << std::endl;
  return false;
}

EdgeSample sampleEdges(neug::Connection& connection, const EdgeGroup& group,
                       double percentage, uint32_t seed, bool& ok) {
  EdgeSample sample(group.variants.size());
  ok = true;
  for (size_t variant_index = 0; variant_index < group.variants.size();
       ++variant_index) {
    const auto& variant = group.variants[variant_index];
    std::ostringstream query;
    query << "MATCH (a:" << variant.source_label
          << ")-[e:" << variant.edge_label
          << "]->(b:" << variant.destination_label << ") RETURN a.id, b.id";
    for (const auto& property : variant.properties)
      query << ", e." << property;
    auto result = connection.Query(query.str(), "read");
    if (!result) {
      std::cerr << "Edge fetch failed: " << result.error().ToString() << '\n'
                << query.str() << std::endl;
      ok = false;
      continue;
    }
    std::vector<EdgeRow> all;
    all.reserve(result->length());
    for (size_t row = 0; row < result->length(); ++row) {
      auto values = parseRow((*advance(*result, row)).ToString());
      if (values.size() != variant.properties.size() + 2) {
        std::cerr << "Unexpected edge row: "
                  << (*advance(*result, row)).ToString() << std::endl;
        ok = false;
        continue;
      }
      all.push_back({std::move(values)});
    }
    std::mt19937 rng(seed + static_cast<uint32_t>(variant_index * 7919));
    std::shuffle(all.begin(), all.end(), rng);
    size_t count = static_cast<size_t>(all.size() * percentage / 100.0);
    if (!all.empty() && percentage > 0.0)
      count = std::max<size_t>(1, count);
    count = std::min(count, all.size());
    sample[variant_index].assign(all.begin(), all.begin() + count);
    std::cout << "    " << variant.source_label << "-[:" << variant.edge_label
              << "]->" << variant.destination_label << ": " << all.size()
              << " total, " << count << " sampled" << std::endl;
  }
  return sample;
}

int64_t sampleSize(const EdgeSample& sample) {
  int64_t size = 0;
  for (const auto& rows : sample)
    size += static_cast<int64_t>(rows.size());
  return size;
}

bool deleteEdges(DirectMutator& mutator, const EdgeGroup& group,
                 const EdgeSample& sample) {
  return mutate(mutator, group, sample, false);
}

bool insertEdges(DirectMutator& mutator, const EdgeGroup& group,
                 const EdgeSample& sample) {
  return mutate(mutator, group, sample, true);
}

}  // namespace bi_test
