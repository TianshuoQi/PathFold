#include "neug/compiler/function/coalesce/coalesce_function.h"

using namespace neug::common;

namespace neug {
namespace function {

void CoalesceFunction::execFunc(
    const std::vector<std::shared_ptr<common::ValueVector>>& parameters,
    const std::vector<common::SelectionVector*>& parameterSelVectors,
    common::ValueVector& result, common::SelectionVector* resultSelVector,
    void* /*dataPtr*/) {
  for (auto selectedPos = 0u; selectedPos < resultSelVector->getSelSize();
       ++selectedPos) {
    auto pos = (*resultSelVector)[selectedPos];
    bool found = false;
    for (auto i = 0u; i < parameters.size(); ++i) {
      const auto& parameter = parameters[i];
      const auto& selVector = *parameterSelVectors[i];
      auto paramPos = parameter->state->isFlat() ? selVector[0] : pos;
      if (!parameter->isNull(paramPos)) {
        result.copyFromVectorData(pos, parameter.get(), paramPos);
        found = true;
        break;
      }
    }
    if (!found) {
      result.setNull(pos, true);
    }
  }
}

static std::unique_ptr<FunctionBindData> bindFunc(
    const ScalarBindFuncInput& input) {
  // The binder coerces same-typed variadic arguments; result is that type.
  LogicalType resultType = input.arguments[0]->getDataType().copy();
  auto bindData = std::make_unique<FunctionBindData>(std::move(resultType));
  for (auto& arg : input.arguments) {
    bindData->paramTypes.push_back(arg->getDataType().copy());
  }
  return bindData;
}

function_set CoalesceFunction::getFunctionSet() {
  function_set result;
  auto function = std::make_unique<ScalarFunction>(
      name, std::vector<LogicalTypeID>{LogicalTypeID::ANY}, LogicalTypeID::ANY,
      execFunc);
  function->bindFunc = bindFunc;
  function->isVarLength = true;
  result.push_back(std::move(function));
  return result;
}

}  // namespace function
}  // namespace neug
