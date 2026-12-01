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
// Keep the production-size verifier's single-open flow intact. This separate
// executable checkpoints a tiny fixture, runs TP, then replays only its WAL.
#define main bi_single_open_verifier_main
#include "verify_bi_social_transactions.cpp"
#undef main

int main(int argc, char** argv) {
  google::InitGoogleLogging(argv[0]);
  FLAGS_logtostderr = true;
  FLAGS_minloglevel = 1;
  if (argc != 3) {
    std::cerr << "Usage: verify_bi_transaction_recovery NEW_DB REPORT_DIR\n";
    return 2;
  }
  setenv("NEUG_ALLOW_LEGACY_FILL_EXPRESSIONS", "1", 1);
  setenv("NEUG_DISABLE_INDEX_REWRITE", "1", 1);
  unsetenv("NEUG_DISABLE_ANCHORED_FILL_MAINTENANCE");
  Reports reports(argv[2]);
  size_t errors = 0, samples = 0, committed = 0;
  try {
    require(!fs::exists(argv[1]) || fs::is_empty(argv[1]),
            "Recovery fixture requires a new empty database directory");
    const auto config =
        parse(load(fs::path(argv[2]) / "validation_input.json"));
    require(config.HasMember("bootstrap"),
            "Recovery driver accepts only the small synthetic fixture");
    auto verifyAll = [&](Engine& engine, const std::string& phase) {
      bool passed = true;
      for (const auto& target : config["targets"].GetArray()) {
        const bool ok = engine.verify(target, phase);
        if (!ok && requiredTarget(target))
          passed = false;
      }
      return passed;
    };
    {
      Engine engine(argv[1], reports, validationMemoryLevel(config));
      engine.bootstrap(config["bootstrap"]);
      engine.cleanup(config["targets"]);
      for (const auto& statement : config["build"].GetArray())
        require(engine.build(statement), "Recovery fixture FILL build failed");
      require(engine.registrations(config["targets"]),
              "Required recovery fixture maintainer missing");
      require(verifyAll(engine, "baseline"),
              "Recovery fixture baseline failed");
      engine.finalCheckpoint();
      reports.emit("checkpoint",
                   {{"status", "passed"}, {"phase", "before_transactions"}});
    }
    Snapshot expectedRecovered;
    {
      Engine engine(argv[1], reports, validationMemoryLevel(config));
      require(engine.registrations(config["targets"]),
              "Required maintainer missing after baseline checkpoint");
      require(verifyAll(engine, "checkpoint_reopen"),
              "Baseline checkpoint changed index values");
      const bi_validation::SourceModel model(config["targets"]);
      std::ifstream input(fs::path(argv[2]) / "samples.jsonl");
      require(input.good(), "Cannot open recovery transaction samples");
      std::string line;
      while (std::getline(input, line)) {
        const auto event = parse(line);
        const auto before = engine.snapshot(engine.fullFocus(), true);
        const auto scope = engine.sourceScope(model, event);
        const auto sourceBefore = engine.sourceState(model, scope);
        const auto sourceExpected =
            engine.expectedSource(model, sourceBefore, event);
        for (const auto* mode : {"exception_abort", "explicit_abort"}) {
          const bool executed = engine.transaction(event, mode);
          std::vector<std::string> differences;
          const auto changed = changedRows(
              before, engine.snapshot(engine.fullFocus(), true), &differences);
          const bool indexes = verifyAll(engine, str(event, "id") + ":" + mode);
          const bool ok = executed && changed == 0 && indexes;
          reports.emit("rollback",
                       {{"id", str(event, "id")},
                        {"kind", str(event, "kind")},
                        {"mode", mode},
                        {"status", ok ? "passed" : "failed"}},
                       {{"changed_state_rows", changed}}, differences);
          require(ok, "Recovery workload rollback probe failed");
        }
        ++samples;
        require(engine.transaction(event), "Recovery workload commit failed");
        ++committed;
        const auto sourceActual = engine.sourceState(model, scope);
        std::vector<std::string> differences;
        const auto mismatch = bi_validation::SourceModel::differences(
            sourceExpected, sourceActual, differences);
        reports.emit("source_verify",
                     {{"id", str(event, "id")},
                      {"kind", str(event, "kind")},
                      {"status", mismatch ? "failed" : "passed"}},
                     {{"mismatches", mismatch}}, differences);
        require(mismatch == 0,
                "Recovery workload independent source model failed");
        differences.clear();
        const auto sourceChanges = bi_validation::SourceModel::differences(
            sourceBefore, sourceActual, differences);
        reports.emit(
            "transaction_effect",
            {{"id", str(event, "id")}, {"kind", str(event, "kind")}},
            {{"changed_source_rows", sourceChanges},
             {"changed_state_rows",
              changedRows(before, engine.snapshot(engine.fullFocus(), true))}});
        require(verifyAll(engine, str(event, "id")),
                "Recovery workload index check failed");
      }
      require(input.eof() && samples == config["samples"].GetUint64(),
              "Recovery workload did not execute every configured sample");
      require(verifyAll(engine, "final"),
              "Recovery workload final index check failed");
      expectedRecovered = engine.snapshot(engine.fullFocus(), true);
      reports.emit("wal_recovery_start",
                   {{"checkpoint_after_transactions", "disabled"}},
                   {{"samples_committed", committed},
                    {"state_rows", expectedRecovered.size()}});
      // Engine closes with checkpoint_on_close=false. The next open must
      // reconstruct all 48 commits, including index writes, from the WAL.
    }
    {
      Engine recovered(argv[1], reports, validationMemoryLevel(config));
      require(recovered.registrations(config["targets"]),
              "Required maintainer missing after WAL recovery");
      std::vector<std::string> differences;
      const auto mismatch = changedRows(
          expectedRecovered, recovered.snapshot(recovered.fullFocus(), true),
          &differences);
      const bool indexes = verifyAll(recovered, "recovery");
      reports.emit(
          "recovery",
          {{"status", mismatch == 0 && indexes ? "passed" : "failed"}},
          {{"mismatches", mismatch}, {"state_rows", expectedRecovered.size()}},
          differences);
      if (mismatch || !indexes)
        ++errors;
    }
    reports.emit("finished", {{"status", errors ? "failed" : "passed"}},
                 {{"errors", errors},
                  {"samples_attempted", samples},
                  {"samples_committed", committed}});
  } catch (const std::exception& e) {
    reports.emit(
        "fatal", {{"error", e.what()}},
        {{"samples_attempted", samples}, {"samples_committed", committed}});
    return 2;
  }
  return errors ? 1 : 0;
}
