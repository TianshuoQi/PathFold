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
#include "neug/main/neug_db.h"
#include "neug/main/connection.h"
#include "framework/typed_scalar_results.h"
#include <rapidjson/document.h>
#include <rapidjson/writer.h>
#include <rapidjson/stringbuffer.h>
#include <barrier>
#include <iostream>
#include <thread>
#include <iterator>
#include <filesystem>
#include "neug/execution/execute/query_cache.h"
#include "neug/compiler/planner/gopt_planner.h"
#include "neug/compiler/main/client_context.h"
#include "neug/compiler/catalog/catalog.h"
#include "neug/compiler/catalog/catalog_entry/index_catalog_entry.h"
#include "neug/compiler/gopt/g_constants.h"
#include "neug/execution/execute/ops/retrieve/direct_degree_aggregate.h"
#include "neug/execution/execute/ops/retrieve/fill_root_post_lookup.h"
using Writer=rapidjson::Writer<rapidjson::StringBuffer>;
void output(Writer& w, neug::result<neug::QueryResult> result) {
 w.StartObject();w.Key("ok");w.Bool(bool(result));
 if(!result) {w.Key("error");w.String(result.error().error_message().c_str());}
 else {
  w.Key("rows");w.StartArray();
  for(size_t row=0;row<result->length();++row) {
   w.StartArray();
   for(const auto& column:result->response().arrays()) {
    auto value=neug::test::scalar_text(column,row);
    if(value)w.String(value->data(),value->size());else w.Null();
   }
   w.EndArray();
  }w.EndArray();
 }
 w.EndObject();
}
int main(int argc,char**argv) {
 if(argc!=2)return 2;
 setenv("NEUG_KEEP_EMPTY_FILL_INDEX","1",1);
 neug::NeugDB db;neug::NeugDBConfig config(argv[1]);
 config.thread_num=4;config.checkpoint_on_close=false;config.compact_on_close=false;
 db.Open(config);auto c=db.Connect();
 const std::string input((std::istreambuf_iterator<char>(std::cin)),{});
 rapidjson::Document document;document.Parse(input.c_str());
 if(document.HasParseError()||!document.IsArray())return 2;
 rapidjson::StringBuffer buffer;Writer w(buffer);w.StartArray();
 size_t i=0;
 for(const auto& action:document.GetArray()) {
  std::cerr<<"INCREMENTAL_AUDIT_BEGIN "<<i<<std::endl;
  try {
   if(action.HasMember("env")) {
    for(auto it=action["env"].MemberBegin();it!=action["env"].MemberEnd();++it)
     if(it->value.IsNull())unsetenv(it->name.GetString());
     else setenv(it->name.GetString(),it->value.GetString(),1);
    w.StartObject();w.Key("ok");w.Bool(true);w.EndObject();
   }else if(action.HasMember("concurrent")) {
    auto queries=action["concurrent"].GetArray();
    std::barrier start(static_cast<std::ptrdiff_t>(queries.Size()));
    std::vector<std::string> results(queries.Size());std::vector<std::thread> threads;
    for(size_t j=0;j<queries.Size();++j)threads.emplace_back([&,j]{
     start.arrive_and_wait();rapidjson::StringBuffer b;Writer wr(b);
     try {output(wr,c->Query(queries[j].GetString()));}
     catch(const std::exception&e){wr.StartObject();wr.Key("ok");wr.Bool(false);wr.Key("error");wr.String(e.what());wr.EndObject();}
     results[j]=b.GetString();
    });
    for(auto&t:threads)t.join();
    w.StartObject();w.Key("concurrent");w.StartArray();
    for(auto&v:results)w.RawValue(v.c_str(),v.size(),rapidjson::kObjectType);
    w.EndArray();w.EndObject();
   }else if(action.HasMember("probe29")) {
    auto planner=std::dynamic_pointer_cast<neug::GOptPlanner>(db.GetPlanner());
    auto* catalog=planner->getClientContext()->getCatalog();
    auto entries=catalog->getExtendedIndexEntries(&neug::Constants::DEFAULT_TRANSACTION);
    if(entries.empty())throw std::runtime_error("probe29 needs an index");
    const auto name=entries[0]->getName();
    std::vector<std::thread> workers;std::vector<std::string> errors(8);
    for(size_t worker=0;worker<errors.size();++worker)workers.emplace_back([&,worker]{
     try {for(size_t j=0;j<20;++j){catalog->markExtendedIndexBuilding(name);catalog->markExtendedIndexReady(name);}}
     catch(const std::exception&e){errors[worker]=e.what();}
    });
    for(auto&t:workers)t.join();
    bool good=true;for(auto&e:errors)good=good&&e.empty();
    w.StartObject();w.Key("ok");w.Bool(good);w.Key("runtime_ready");w.Bool(!catalog->isExtendedIndexBuilding(name));w.EndObject();
   }else if(action.HasMember("cache_version")) {
    w.StartObject();w.Key("ok");w.Bool(true);w.Key("version");w.Uint64(db.GetQueryCache()->version());w.EndObject();
   }else if(action.HasMember("probe11")) {
    using namespace neug::execution;
    auto label=[&](const char* n){return db.schema().get_vertex_label_id(n);};
    auto edge=[&](const char* n){return db.schema().get_edge_label_id(n);};
    physical::PhysicalPlan plan;
    for(int j=0;j<9;++j)plan.add_plan();
    auto* scan=plan.mutable_plan(0)->mutable_opr()->mutable_scan();
    scan->mutable_params()->add_tables()->set_id(label("FORUM"));
    auto* container=plan.mutable_plan(1)->mutable_opr()->mutable_edge();
    container->mutable_params()->add_tables()->set_id(edge("CONTAINEROF"));container->set_direction(physical::EdgeExpand::OUT);
    auto* path=plan.mutable_plan(2)->mutable_opr()->mutable_path();
    path->mutable_base()->mutable_edge_expand()->mutable_params()->add_tables()->set_id(edge("REPLYOF"));
    path->mutable_base()->mutable_edge_expand()->set_direction(physical::EdgeExpand::IN);
    path->mutable_hop_range()->set_lower(0);path->mutable_hop_range()->set_upper(1);
    auto* message=plan.mutable_plan(3)->mutable_opr()->mutable_vertex();
    message->mutable_params()->add_tables()->set_id(label("COMMENT"));message->mutable_params()->add_tables()->set_id(label("POST"));
    auto* creator=plan.mutable_plan(4)->mutable_opr()->mutable_edge();
    creator->mutable_params()->add_tables()->set_id(edge("HASCREATOR"));creator->set_direction(physical::EdgeExpand::OUT);
    plan.mutable_plan(5)->mutable_opr()->mutable_project();
    auto* group=plan.mutable_plan(6)->mutable_opr()->mutable_group_by();
    group->add_mappings();group->add_mappings();group->add_functions()->set_aggregate(physical::GroupBy::AggFunc::COUNT_DISTINCT);
    auto* project=plan.mutable_plan(7)->mutable_opr()->mutable_project();
    auto* load=plan.mutable_plan(8)->mutable_opr()->mutable_load_edge();
    for(int j=0;j<3;++j){project->add_mappings()->mutable_alias()->set_value(j);load->add_property_mappings()->mutable_property()->mutable_key()->set_name(j==2?"messageCount":"id");}
    load->mutable_edge_type()->mutable_type_name()->set_id(edge("BI4_MESSAGE_COUNT"));
    load->mutable_edge_type()->mutable_src_type_name()->set_id(label("FORUM"));
    load->mutable_edge_type()->mutable_dst_type_name()->set_id(label("PERSON"));
    auto result=ops::Bi4MessageCountAggregateOprBuilder(false).Build(db.schema(),ContextMeta{},plan,0);
    w.StartObject();w.Key("ok");w.Bool(true);w.Key("accepts_bounded_path_without_aggregate_argument");w.Bool(result && result->first!=nullptr);w.EndObject();
   }else if(action.HasMember("probe9")) {
    using namespace neug::execution;
    const auto person=db.schema().get_vertex_label_id("PERSON");
    const auto knows=db.schema().get_edge_label_id("KNOWS");
    auto probe=[&](bool reply) {
     physical::PhysicalPlan plan;
     auto add=[&](int kind) {auto* op=plan.add_plan()->mutable_opr();
      switch(kind){case 0:op->mutable_scan();break;case 1:op->mutable_edge();break;case 2:op->mutable_vertex();break;case 3:op->mutable_project();break;case 4:op->mutable_join();break;case 5:op->mutable_group_by();break;}
     };
     if(reply)for(auto kind:{0,1,2,3,4,3,5,3})add(kind);
     else for(auto kind:{4,3,5,3})add(kind);
     auto* load=plan.add_plan()->mutable_opr()->mutable_load_edge();load->set_is_create_index(true);
     load->mutable_edge_type()->mutable_type_name()->set_id(knows);
     load->mutable_edge_type()->mutable_src_type_name()->set_id(person);
     load->mutable_edge_type()->mutable_dst_type_name()->set_id(person);
     std::vector<std::string> names=reply?std::vector<std::string>{"id","id","bi14_case1_fwd","bi15_post_fwd"}:std::vector<std::string>{"id","id","bi14_case2_rev"};
     for(size_t j=0;j<names.size();++j){auto* mapping=load->add_property_mappings();mapping->mutable_property()->mutable_key()->set_name(names[j]);mapping->mutable_data()->add_operators()->mutable_var()->mutable_tag()->set_id(j);}
     ContextMeta meta;
     auto result=reply?ops::FusedBiReplyCountsFillOprBuilder{}.Build(db.schema(),meta,plan,0):ops::FusedBiKnowsInteractionFillOprBuilder{}.Build(db.schema(),meta,plan,0);
     return result && result->first!=nullptr;
    };
    w.StartObject();w.Key("ok");w.Bool(true);w.Key("reply_accepts_empty_prefix");w.Bool(probe(true));w.Key("interaction_accepts_empty_prefix");w.Bool(probe(false));w.EndObject();
   }else if(action.HasMember("source_timing")) {
    const auto timing=db.getFillIndexRegistry().GetMaintenanceTiming(
        action["source_timing"].GetString());
    w.StartObject();w.Key("ok");w.Bool(true);
    w.Key("source_full");w.Int64(timing.source_full_refreshes);
    w.Key("source_keys");w.Int64(timing.source_keys_evaluated);
    w.EndObject();
   }else if(action.HasMember("mkdir")) {
    std::filesystem::create_directory(std::string(argv[1])+"/"+action["mkdir"].GetString());
    w.StartObject();w.Key("ok");w.Bool(true);w.EndObject();
   }else if(action.HasMember("rmdir")) {
    std::filesystem::remove(std::string(argv[1])+"/"+action["rmdir"].GetString());
    w.StartObject();w.Key("ok");w.Bool(true);w.EndObject();
   }else if(action.HasMember("drop_first")) {
    auto indexes=c->Query("CALL show_indexes() RETURN *");
    if(!indexes || indexes->length()==0)throw std::runtime_error("no index to drop");
    auto name=indexes->response().arrays(1).string_array().values(0);
    output(w,c->Query("CALL drop_index('"+std::string(action["drop_first"].GetString())+"','"+name+"')"));
   }else if(action.HasMember("dag")) {
    std::vector<neug::ParallelIndexTask> tasks;
    for(const auto&q:action["dag"].GetArray()) {
     neug::ParallelIndexTask task;task.name=std::to_string(tasks.size());
     task.query=q.GetString();task.access_mode="u";task.exclusive_group="incremental_audit";
     tasks.push_back(std::move(task));
    }
    auto result=c->QueryParallelIndexTasks(tasks,2);
    w.StartObject();w.Key("ok");w.Bool(bool(result));
    if(!result){w.Key("error");w.String(result.error().error_message().c_str());}w.EndObject();
   }else if(action.HasMember("parallel")) {
    std::vector<std::string> queries;
    for(const auto&q:action["parallel"].GetArray())queries.emplace_back(q.GetString());
    auto result=c->QueryParallelNodeFills(queries,2);
    w.StartObject();w.Key("ok");w.Bool(bool(result));
    if(!result){w.Key("error");w.String(result.error().error_message().c_str());}w.EndObject();
   }else { output(w,c->Query(action["query"].GetString())); }
  }catch(const std::exception&e) {
   w.StartObject();w.Key("ok");w.Bool(false);w.Key("error");w.String(e.what());w.EndObject();
  }
  std::cerr<<"INCREMENTAL_AUDIT_END "<<i++<<std::endl;
 }
 w.EndArray();std::cout<<buffer.GetString()<<std::endl;
 c->Close();db.Close();
}
