#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# Copyright 2020 Alibaba Group Holding Limited. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#

import random

import elle_tester as elle
import networkx as nx


# Read dependencies: all read results are stored in results from fewest to most elements; transactions with the same result are grouped in ids
# e.g. results=[[], [1, 2], [1, 2, 3]], ids=[[], [1], [2, 3]]
# means the initial state is empty, transaction id=1 read [1, 2], and transactions id=2,3 read [1, 2, 3]
class ReadDependency:
    results: list[list[int]]
    ids: list[list[int]]

    def __init__(self):
        self.results = []
        self.ids = []


class ElleTesterInsertEdge(elle.ElleTester):
    def __init__(self):
        super().__init__()
        self.num_of_nodes = 2
        self.num_of_query = 1
        self.num_of_trans = 100

    # Initialize the database
    # Create Person vertices for edge Read/Insert
    def init(self):
        super().init()
        elle.send(self.endpoint, "CREATE NODE TABLE Person(id INT64, PRIMARY KEY (id))")
        elle.send(
            self.endpoint, "CREATE REL TABLE Knows(FROM Person TO Person, id INT64)"
        )
        for i in range(1, self.num_of_nodes + 1):
            elle.send(self.endpoint, f"CREATE (p: Person {{id: {i}}});")
            self.track_id[i] = 0

    # Generate random queries
    def generate_single_query(self, tot_id):
        if random.random() > 0.5:
            # Generate vertex operations
            if random.random() > 0.3:
                return "Insert", "Person", [tot_id]
            else:
                return "Read", "Person", []
        else:
            # Generate edge operations
            start_node = random.randint(1, self.num_of_nodes)
            end_node = random.randint(1, self.num_of_nodes)
            if random.random() > 0.3:
                return "Insert", f"Knows|{start_node}|{end_node}", [tot_id]
            else:
                return "Read", f"Knows|{start_node}|{end_node}", []

    # Sort and merge the read results
    def grouping_results(
        self,
        target: str,
        results: list[[int, elle.QueryTriplet]],
        dependency: ReadDependency,
    ):
        # Step 1: read the final result
        query_str = elle.construct_query("Read", target, None)
        result = elle.send(self.endpoint, query_str)
        full_version = [row[0] for row in result]
        print("full_version:", full_version)

        # Step 2: read results may be out of order, so fix the order within each read (using the full version as the reference)
        index_map = {item: i for i, item in enumerate(full_version)}
        for result in results:
            result[1].result.sort(key=lambda x: index_map[x])

        # Step  3: sort by the number of elements read
        sorted_results = sorted(results, key=lambda x: len(x[1].result))
        print("sorted_results:")
        for result in sorted_results:
            print(result)

        # Step 4: merge identical read results
        dependency.results = [[]]
        dependency.ids = [[]]
        for trans_id, triplet in sorted_results:
            if len(triplet.result) == len(dependency.results[-1]):
                # The same length means the same read result
                dependency.ids[-1].append(trans_id)
            else:
                # Otherwise it is a new read result
                dependency.results.append(triplet.result)
                dependency.ids.append([trans_id])
        if dependency.results[-1] != full_version:
            dependency.results.append(full_version)
            dependency.ids.append([])

    def connect_dependency_edges(self, dependency: ReadDependency):
        # 1. r-r edges: adjacent read results have an ordering dependency
        print("Step 1: r-r edge")
        for i in range(len(dependency.results) - 1):
            for id_1 in dependency.ids[i]:
                for id_2 in dependency.ids[i + 1]:
                    elle.connect(self.G, "rr", id_1, id_2)

        # 2. i-r / r-i edges: the difference between two adjacent read results is the inserts between the two reads
        print("Step 2: i-r / r-i edge")
        for i in range(len(dependency.results) - 1):
            prev_read_result = dependency.results[i]
            succ_read_result = dependency.results[i + 1]
            for j in range(len(prev_read_result), len(succ_read_result)):
                new_x = succ_read_result[j]
                for id_1 in dependency.ids[i]:
                    elle.connect(self.G, "ri", id_1, self.track_id[new_x])
                for id_2 in dependency.ids[i + 1]:
                    elle.connect(self.G, "ir", self.track_id[new_x], id_2)

    # Build the dependency graph
    def build_graph(self):
        # Step 1: group all read results by target
        read_results = {}
        for transaction in self.transactions.values():
            for query in transaction.queries:
                if query.operator == "Read":
                    read_results.setdefault(query.target, []).append(
                        [transaction.id, query]
                    )

        # Step 2: for each target, build the dependency edges
        for target, results in read_results.items():
            print("--------------------------------")
            print("Update the dependency graph for", target)
            print("--------------------------------")

            # Step 2.1: sort and merge the read results
            dependency = ReadDependency()
            self.grouping_results(target, results, dependency)
            print("Discretization:")
            for i in range(len(dependency.results)):
                print(dependency.ids[i], dependency.results[i])

            # Step 2.2: build the dependency edges
            self.connect_dependency_edges(dependency)

        # Step 3: add the linearizability dependencies
        self.connect_linearizability_edges()


def test_elle_insert_concurrent():
    # Test Read/Insert concurrent dependency detection.
    elle_tester = ElleTesterInsertEdge()
    elle_tester.start_test()
