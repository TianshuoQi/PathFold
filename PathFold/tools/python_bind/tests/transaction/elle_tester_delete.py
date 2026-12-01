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


class ElleTesterDelete(elle.ElleTester):
    def __init__(self):
        super().__init__()
        self.num_of_nodes = 2
        self.num_of_query = 1
        self.num_of_trans = 100

    # Initialize the database
    # Create Person vertices for edge Read/Insert/Delete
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
        op = random.choices(["Read", "Insert", "Delete"], weights=[5, 3, 2], k=1)[0]
        if random.random() > 1:
            # Generate vertex operations
            if op == "Insert":
                return "Insert", "Person", [tot_id]
            elif op == "Delete":
                return "Delete", "Person", [tot_id]
            else:
                return "Read", "Person", []
        else:
            # Generate edge operations
            start_node = random.randint(1, self.num_of_nodes)
            end_node = random.randint(1, self.num_of_nodes)
            if op == "Insert":
                return "Insert", f"Knows|{start_node}|{end_node}", [tot_id]
            elif op == "Delete":
                return "Delete", f"Knows|{start_node}|{end_node}", [tot_id]
            else:
                return "Read", f"Knows|{start_node}|{end_node}", []

    def connect_dependency_edges(self, dependency: ReadDependency):
        # 1. r-r / r-d / d-r edges: adjacent read/delete operations depend on each other
        # r-r edges follow from the subset relation of read results; r-d / d-r edges follow from the global lock of delete
        print("Step 1: r-r / r-d / d-r edge")
        for i in range(len(dependency.results) - 1):
            for id_1 in dependency.ids[i]:
                for id_2 in dependency.ids[i + 1]:
                    elle.connect(self.G, "rr/rd/dr", id_1, id_2)

        for i in range(len(dependency.results) - 1):
            # Enumerate adjacent pairs of read_result
            # Two reads separated by a delete are also counted
            # Make sure the last one is the final_version read result, so that i+2 stays in bounds
            prev_read_id = i
            succ_read_id = i + 1
            if dependency.results[prev_read_id] == [None]:
                continue
            while dependency.results[succ_read_id] == [None]:
                succ_read_id += 1

            prev_read_set = set(dependency.results[prev_read_id])
            succ_read_set = set(dependency.results[succ_read_id])

            print("Step 2: i-r / r-i edge")
            print("prev_read_set:", prev_read_set, "succ_read_set:", succ_read_set)
            # 2. i-r / r-i edges: the elements added between two adjacent read results are the inserts between the two reads
            for ins_x in succ_read_set - prev_read_set:
                for id_1 in dependency.ids[prev_read_id]:
                    elle.connect(self.G, "ri", id_1, self.track_id[ins_x])
                for id_2 in dependency.ids[succ_read_id]:
                    elle.connect(self.G, "ir", self.track_id[ins_x], id_2)

            print("Step 3: d-r / r-d edge")
            print("prev_read_set:", prev_read_set, "succ_read_set:", succ_read_set)
            # 3. d-r / r-d edges: the elements removed between two adjacent read results are the deletes between the two reads
            for del_x in prev_read_set - succ_read_set:
                for id_1 in dependency.ids[prev_read_id]:
                    elle.connect(self.G, "rd", id_1, self.track_id[del_x] + 10000)
                for id_2 in dependency.ids[succ_read_id]:
                    elle.connect(self.G, "dr", self.track_id[del_x] + 10000, id_2)

    def solve_overlap_results(self, results):
        # Resolve possible ordering dependencies when read and delete operations overlap in time
        for i in range(len(results)):
            if results[i].queries[0].operator == "Delete":
                delete_id = results[i].queries[0].result[0]
                head = []
                tail = []
                # Search forward until the next Delete operation
                j = i + 1
                while j < len(results):
                    if results[j].queries[0].operator == "Delete":
                        break
                    # If they overlap and a delete result exists, put it in head, otherwise in tail
                    if (
                        results[j].queries[0].operator == "Read"
                        and results[j].start_time < results[i].end_time
                        and delete_id in results[j].queries[0].result
                    ):
                        head.append(results[j])
                        print("SWAP:")
                        print(
                            results[i].id,
                            results[i].queries[0].operator,
                            results[i].queries[0].result,
                            results[i].start_time,
                            results[i].end_time,
                        )
                        print(
                            results[j].id,
                            results[j].queries[0].operator,
                            results[j].queries[0].result,
                            results[j].start_time,
                            results[j].end_time,
                        )
                    else:
                        tail.append(results[j])
                    j += 1
                # Merge the head list, result i and the tail list, and put them back in place
                results[i:j] = head + [results[i]] + tail

    # Sort and merge the read results
    def grouping_results(
        self,
        results: list[[int, elle.QueryTriplet]],
        dependency: ReadDependency,
    ):
        # Step  1: sort by the number of elements read
        sorted_results = sorted(results, key=lambda x: len(x[1].result))

        # Step 2: merge identical read results
        for trans_id, triplet in sorted_results:
            if triplet.result == dependency.results[-1]:
                dependency.ids[-1].append(trans_id)
            else:
                # Otherwise it is a new read result
                dependency.results.append(triplet.result)
                dependency.ids.append([trans_id])

    def build_graph(self):
        # Step 1: group all read and delete results by target
        read_delete_results = {}
        for transaction in self.transactions.values():
            for query in transaction.queries:
                if query.operator == "Read" or query.operator == "Delete":
                    read_delete_results.setdefault(query.target, []).append(transaction)

        # Step 2: for each target, split the results into blocks at delete results
        for target, results in read_delete_results.items():
            print("--------------------------------")
            print("Update the dependency graph for", target)
            print("--------------------------------")

            # Step 2.1: sort the results by timestamp
            sorted_results = sorted(results, key=lambda t: t.end_time)
            self.solve_overlap_results(sorted_results)

            # Step 2.2: split into blocks at delete results
            dependency = ReadDependency()
            dependency.results = [[]]
            dependency.ids = [[]]
            read_block = []

            for t in sorted_results:
                if t.queries[0].operator == "Read":
                    # On a read, add it to the current read block
                    read_block.append([t.id, t.queries[0]])
                elif t.queries[0].operator == "Delete":
                    # On a delete, merge and sort the current read block
                    self.grouping_results(read_block, dependency)
                    read_block = []
                    dependency.results.append([None])
                    dependency.ids.append([t.id + 10000])

            # Step 2.3: append the final read result
            query_str = elle.construct_query("Read", target, None)
            result = elle.send(self.endpoint, query_str)
            final_version = [row[0] for row in result]
            print("final_version:", final_version)
            if dependency.results[-1] != final_version:
                dependency.results.append(final_version)
                dependency.ids.append([])
            print("Discretization:")
            for i in range(len(dependency.results)):
                if dependency.results[i] == [None]:
                    print("Transaction:", dependency.ids[i], "Delete")
                else:
                    print(
                        "Transaction:",
                        dependency.ids[i],
                        "Read:",
                        dependency.results[i],
                    )

            # Step 2.4: build the dependency edges
            self.connect_dependency_edges(dependency)

            # Step 2.5: add the linearizability dependencies
            self.connect_linearizability_edges()


def test_elle_delete_concurrent():
    # Test Read/Insert concurrent dependency detection.
    elle_tester = ElleTesterDelete()
    elle_tester.start_test()
