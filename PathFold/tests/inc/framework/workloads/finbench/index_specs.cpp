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

EdgeGroup finbenchPersonInvestCompany() {
  return group("PersonInvestCompany",
               {edge("Person", "PersonInvestCompany", "Company",
                     {"ratio", "timestamp"})});
}

EdgeGroup finbenchPersonGuaranteePerson() {
  return group("PersonGuaranteePerson",
               {edge("Person", "PersonGuaranteePerson", "Person",
                     {"timestamp", "relation"})});
}

EdgeGroup finbenchPersonApplyLoan() {
  return group("PersonApplyLoan", {edge("Person", "PersonApplyLoan", "Loan",
                                        {"timestamp", "org"})});
}

EdgeGroup finbenchAccountTransferAccount() {
  return group("AccountTransferAccount",
               {edge("Account", "AccountTransferAccount", "Account",
                     {"amount", "timestamp", "orderNum", "comment",
                      "payType", "goodsType"})});
}

EdgeGroup finbenchAccountWithdrawAccount() {
  return group("AccountWithdrawAccount",
               {edge("Account", "AccountWithdrawAccount", "Account",
                     {"amount", "timestamp"})});
}

EdgeGroup finbenchLoanDepositAccount() {
  return group(
      "LoanDepositAccount",
      {edge("Loan", "LoanDepositAccount", "Account", {"amount", "timestamp"})});
}

EdgeGroup finbenchAccountRepayLoan() {
  return group("AccountRepayLoan", {edge("Account", "AccountRepayLoan", "Loan",
                                         {"amount", "timestamp"})});
}

}  // namespace

std::vector<IndexSpec> finbenchIndexSpecs() {
  std::vector<IndexSpec> specs = {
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
        withFillTargets(
            finbenchAccountTransferAccount(),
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
       {"MATCH (p:Person) RETURN p.id, p.tcr10InvestCompanyCount",
        "MATCH (a:Person)-[e:FINBENCH_TCR10_INTERSECTION]->(b:Person) "
        "RETURN a.id, b.id, e.sharedCompanyCount"},
       {withFillTargets(finbenchPersonInvestCompany(),
                        {"Person(tcr10InvestCompanyCount)",
                         "FINBENCH_TCR10_INTERSECTION()"})},
       {"DROP TABLE IF EXISTS FINBENCH_TCR10_INTERSECTION",
        "ALTER TABLE Person DROP IF EXISTS tcr10InvestCompanyCount"}},
      {"finbench_tcr11",
       {"MATCH (p:Person) RETURN p.id, p.tcr11LoanAmount, p.tcr11LoanCount"},
       {withFillTargets(finbenchPersonGuaranteePerson(),
                        {"Person(tcr11LoanAmount,tcr11LoanCount)"}),
        withFillTargets(finbenchPersonApplyLoan(),
                        {"Person(tcr11LoanAmount,tcr11LoanCount)"})},
       dropProperties({{"Person", "tcr11LoanAmount"},
                       {"Person", "tcr11LoanCount"},
                       {"Company", "tcr11InvestAmount"}})},
      {"finbench_tcr13",
       {"MATCH (a:Account)-[e:FINBENCH_TCR13_TRANSFER_AGG]->(b:Account) "
        "RETURN a.id, b.id, e.transferAmount"},
       {withFillTargets(finbenchAccountTransferAccount(),
                        {"FINBENCH_TCR13_TRANSFER_AGG()"}),
        withFillTargets(
            group("CompanyOwnAccount", {edge("Company", "CompanyOwnAccount",
                                             "Account", {"timestamp"})}),
            {"FINBENCH_TCR13_TRANSFER_AGG()"})},
       dropTables({"FINBENCH_TCR13_TRANSFER_AGG"})},
  };
  for (auto& spec : specs)
    for (auto& group : spec.edge_groups)
      for (auto& variant : group.variants) variant.delete_by_properties = true;
  return specs;
}

}  // namespace inc_test
