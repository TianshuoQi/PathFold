#pragma once

#include "neug/compiler/function/scalar_function.h"

namespace neug {
namespace function {

// COALESCE(a, b, ...): the value of the first non-NULL argument. Variadic;
// the binder matches same-typed arguments and the result type is that type.
// Used by the rewriter's zero-if-null guard instead of the CASE spelling so
// the target dialect (Kuzu/Neo4j) plans it as a plain coalesce.
struct CoalesceFunction {
  static constexpr const char* name = "COALESCE";

  static function_set getFunctionSet();

  static void execFunc(
      const std::vector<std::shared_ptr<common::ValueVector>>& parameters,
      const std::vector<common::SelectionVector*>& parameterSelVectors,
      common::ValueVector& result, common::SelectionVector* resultSelVector,
      void* dataPtr = nullptr);
};

}  // namespace function
}  // namespace neug
