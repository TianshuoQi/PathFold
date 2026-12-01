MATCH ()-[derived:FINBENCH_TCR6_AGG|FINBENCH_WITHDRAW_AGG|FINBENCH_TRANSFER_AGG|FINBENCH_TCR13_TRANSFER_AGG|FINBENCH_PERSON_JACCARD|FINBENCH_TCR10_INTERSECTION]->()
CALL (derived) {
  DELETE derived
} IN TRANSACTIONS OF 10000 ROWS;

MATCH (account:Account)
CALL (account) {
  REMOVE account.aggregateStartTime,
         account.aggregateEndTime,
         account.aggregateThreshold,
         account.transferInCount,
         account.transferInAmount,
         account.transferInMax,
         account.transferOutCount,
         account.transferOutAmount,
         account.transferOutMax,
         account.withdrawInAmount,
         account.withdrawOutCount,
         account.withdrawOutAmount,
         account.depositInAmount,
         account.repayOutAmount,
         account.tcr9DepositAmount,
         account.tcr9RepayAmount,
         account.tcr9LoanPairCount,
         account.tcr9TransferInAmount,
         account.tcr9TransferInCount,
         account.tcr9TransferOutAmount,
         account.tcr9TransferOutCount,
         account.blockedTransferInCount,
         account.tcr6TransferInCount,
         account.tcr6TransferInSum,
         account.tcr7InCount,
         account.tcr7InAmount,
         account.tcr7OutCount,
         account.tcr7OutAmount,
         account.tcr7PathCount,
         account.tcr7InOutRatio,
         account.tsr2TransferOutAmount,
         account.tsr2TransferOutMax,
         account.tsr2TransferOutCount,
         account.tsr2TransferInAmount,
         account.tsr2TransferInMax,
         account.tsr2TransferInCount,
         account.tsr3TransferInCount,
         account.tsr3BlockedTransferInCount
} IN TRANSACTIONS OF 10000 ROWS;

MATCH (person:Person)
CALL (person) {
  REMOVE person.loanAmount,
         person.loanCount,
         person.tcr11LoanAmount,
         person.tcr11LoanCount,
         person.investCompanyCount,
         person.tcr10InvestCompanyCount,
         person.jaccardStartTime,
         person.jaccardEndTime
} IN TRANSACTIONS OF 10000 ROWS;

MATCH (company:Company)
CALL (company) {
  REMOVE company.investAmount,
         company.tcr11InvestAmount
} IN TRANSACTIONS OF 10000 ROWS;
