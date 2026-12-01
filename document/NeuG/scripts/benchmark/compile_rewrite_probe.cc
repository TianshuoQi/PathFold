// Compile queries directly, bypassing the cache; native rewrite timers go to stderr.
#include <cstdlib>
#include <fstream>
#include <iostream>
#include <sstream>
#include <stdexcept>
#include <string>

#include "neug/compiler/planner/graph_planner.h"
#include "neug/main/neug_db.h"

int main(int argc, char** argv) {
  if (argc != 6) {
    std::cerr << "Usage: compile_rewrite_probe DB QUERY_TSV WARMUPS SAMPLES THREADS\n"
                 "TSV columns: label, query file, optional allowed rewrite targets\n";
    return 2;
  }
  try {
    const int warmups = std::stoi(argv[3]), samples = std::stoi(argv[4]);
    const int threads = std::stoi(argv[5]);
    if (warmups < 0 || samples <= 0 || threads <= 0) {
      throw std::invalid_argument("invalid sample or thread count");
    }
    std::ifstream manifest(argv[2]);
    if (!manifest) throw std::runtime_error("cannot open query manifest");
    setenv("NEUG_PROFILE_INDEX_REWRITE", "1", 1);
    unsetenv("NEUG_DISABLE_INDEX_REWRITE");
    neug::NeugDBConfig config(argv[1], threads);
    config.mode = neug::DBMode::READ_ONLY;
    config.memory_level = 1;
    config.enable_auto_compaction = false;
    config.checkpoint_on_close = false;
    neug::NeugDB db;
    if (!db.Open(config)) throw std::runtime_error("cannot open database");
    std::cout << "label,phase,sample,compiled\n";
    std::string line;
    int query_count = 0;
    while (std::getline(manifest, line)) {
      if (line.empty()) continue;
      std::istringstream fields(line);
      std::string label, path, allowed;
      std::getline(fields, label, '\t');
      std::getline(fields, path, '\t');
      std::getline(fields, allowed, '\t');
      if (label.empty() || label.find_first_of(", \r\n") != std::string::npos) {
        throw std::runtime_error("invalid label");
      }
      std::ifstream input(path);
      if (!input) throw std::runtime_error("cannot open query: " + path);
      std::stringstream query;
      query << input.rdbuf();
      if (allowed.empty()) unsetenv("NEUG_INDEX_REWRITE_ALLOW_TARGETS");
      else setenv("NEUG_INDEX_REWRITE_ALLOW_TARGETS", allowed.c_str(), 1);
      for (int i = 0; i < warmups + samples; ++i) {
        const std::string phase = i < warmups ? "warmup" : "formal";
        const int index = i < warmups ? i : i - warmups;
        const std::string id = label + ":" + phase + ":" + std::to_string(index);
        setenv("NEUG_INDEX_REWRITE_PROFILE_LABEL", id.c_str(), 1);
        std::cerr << "COMPILE_BEGIN " << id << '\n';
        auto plan = db.GetPlanner()->compilePlan("// " + id + "\n" + query.str());
        std::cout << label << ',' << phase << ',' << index << ',' << plan.has_value() << std::endl;
        if (!plan.has_value()) {
          std::cerr << "COMPILE_FAILED " << id << ' ' << plan.error().ToString() << '\n';
          return 1;
        }
        std::cerr << "COMPILE_OK " << id << '\n';
      }
      ++query_count;
    }
    db.Close();
    if (!query_count) throw std::runtime_error("empty query manifest");
  } catch (const std::exception& error) {
    std::cerr << error.what() << '\n';
    return 1;
  }
}
