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
// Reuse the validated TP operation binding and source-oracle implementation.
// Correctness checks are optional and stay outside transaction timing.
// The small synthetic fixture enables per-transaction index checks.
#define main bi_single_open_verifier_main
#include "verify_bi_social_transactions.cpp"
#undef main

int main(int argc, char** argv) {
  google::InitGoogleLogging(argv[0]);
  FLAGS_logtostderr = true;
  FLAGS_minloglevel = 1;
  if (argc != 3) {
    std::cerr << "Usage: benchmark_bi_transactions DISPOSABLE_DB REPORT_DIR\n"
                 "Use benchmark_bi_transactions.py to prepare and clean copies.\n";
    return 2;
  }
  setenv("NEUG_ALLOW_LEGACY_FILL_EXPRESSIONS", "1", 1);
  setenv("NEUG_DISABLE_INDEX_REWRITE", "1", 1);
  unsetenv("NEUG_DISABLE_ANCHORED_FILL_MAINTENANCE");
  Reports reports(argv[2]);
  size_t committed = 0;
  std::string current;
  try {
    const fs::path report(argv[2]);
    const auto config = parse(load(report / "benchmark_input.json"));
    const bool indexed = config["indexed"].GetBool();
    const bool verify = config["verify_indexes"].GetBool();
    const bool verifySource = config["verify_source"].GetBool();
    const bool verifyEach = config.HasMember("verify_each_transaction") &&
                            config["verify_each_transaction"].GetBool();
    const size_t warmup = config["warmup"].GetUint64();
    const size_t expected = config["transaction_count"].GetUint64();
    require(expected > warmup, "No measured transactions");
    require(config["targets"].Size() == 18, "Expected 18 maintainable BI targets");
    const auto opened = Clock::now();
    Engine engine(argv[1], reports, validationMemoryLevel(config));
    reports.emit("open_timing", {}, {{"elapsed_ms", elapsed(opened)}});
    if (config.HasMember("bootstrap")) engine.bootstrap(config["bootstrap"]);
    engine.cleanup(config["cleanup_targets"]);
    require(!engine.hasMaintainers(), "Inherited maintainers remain after cleanup");
    const auto buildStart = Clock::now();
    if (indexed) {
      for (const auto& statement : config["build"].GetArray())
        require(engine.build(statement), "BI index build failed");
      require(engine.registrations(config["targets"]),
              "A required BI maintainer is not registered");
    }
    reports.emit("index_setup", {{"variant", indexed ? "indexed" : "unindexed"}},
                 {{"elapsed_ms", elapsed(buildStart)},
                  {"required_indexes", indexed ? 18u : 0u}});
    auto verifyAll = [&](const std::string& phase) {
      if (!indexed || !verify) return;
      for (const auto& target : config["targets"].GetArray())
        require(engine.verify(target, phase), "Index oracle failed at " + phase);
    };
    verifyAll("baseline");
    const bi_validation::SourceModel sourceModel(config["cleanup_targets"]);
    std::ifstream stream(report / "transactions.jsonl");
    require(stream.good(), "Cannot open benchmark transaction history");
    std::string line;
    while (std::getline(stream, line)) {
      const auto event = parse(line);  // Outside transaction timing.
      current = str(event, "id");
      bi_validation::SourceScope scope;
      bi_validation::SourceState expectedSource;
      if (verifySource) {
        scope = engine.sourceScope(sourceModel, event);
        expectedSource = engine.expectedSource(
            sourceModel, engine.sourceState(sourceModel, scope), event);
      }
      const auto t = engine.benchmarkTransaction(event);
      ++committed;
      if (!indexed)
        require(t.maintenance_ns == 0 && t.maintenance_callbacks == 0,
                "Unindexed control unexpectedly invoked a maintainer");
      reports.emit("transaction_timing",
                   {{"id", current}, {"kind", str(event, "kind")},
                    {"status", "committed"},
                    {"variant", indexed ? "indexed" : "unindexed"},
                    {"phase", committed <= warmup ? "warmup" : "measured"}},
                   {{"ordinal", committed}, {"operations", event["operations"].Size()},
                    {"total_ns", t.total_ns}, {"commit_ns", t.commit_ns},
                    {"maintenance_ns", t.maintenance_ns},
                    {"pure_transaction_ns", t.pure_transaction_ns},
                    {"maintenance_callbacks", t.maintenance_callbacks},
                    {"outermost_callbacks", t.outermost_callbacks},
                    {"inclusive_edge_callback_ns", t.inclusive_edge_callback_ns}});
      if (verifySource) {
        std::vector<std::string> differences;
        const auto mismatch = bi_validation::SourceModel::differences(
            expectedSource, engine.sourceState(sourceModel, scope), differences);
        reports.emit("source_verify", {{"id", current},
                     {"status", mismatch ? "failed" : "passed"}},
                     {{"mismatches", mismatch}}, differences);
        require(mismatch == 0, "Independent source model disagrees after " + current);
      }
      if (verifyEach) verifyAll(current);
    }
    require(stream.eof() && committed == expected, "Incomplete transaction history");
    verifyAll("final");
    reports.emit("finished", {{"status", "passed"}},
                 {{"committed", committed}, {"warmup", warmup},
                  {"measured", committed - warmup}});
    return 0;
  } catch (const std::exception& e) {
    reports.emit("finished", {{"status", "failed"}, {"id", current},
                             {"error", e.what()}}, {{"committed", committed}});
    return 1;
  }
}
