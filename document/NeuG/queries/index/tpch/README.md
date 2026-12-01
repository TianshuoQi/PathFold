# NeuG TPC-H indexes

The shared `index.cypher` declares properties and builds static indexes for the 15 measured queries. Each `q<N>/index.cypher` contains the query-specific definitions. Q5 uses the Orders-to-Nation relationship `TPCH_Q5_LOCAL_REV` to aggregate revenue by order and supplier nation.

Q3, Q12, Q13, Q14, Q15, Q19 and Q20 have parameterized definitions. Keep the target column and replace its previous FILL before the next group. In placeholder order the inputs are date (Q3), shipmode1/date/dateEnd followed by shipmode2/date/dateEnd (Q12), commentCore (Q13), date/dateEnd (Q14, Q15 and Q20), and each of quantity1, quantity2 and quantity3 twice (Q19).
