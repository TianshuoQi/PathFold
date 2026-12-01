# Exp5 · Storage-budget index selection

Run Greedy, exact OPT and frequency-based selection for BI and LSQB. BI uses 4, 8, 16, 32 and 64 MB. LSQB uses 1, 2, 4, 8 and 16 MB. The [input directories](inputs/) contain the workload histories. Supply the prepared metadata, native executables, matching shared libraries and independent SF1 databases described in the [execution guide](scripts/README.md).

The selection stage writes the chosen definitions for each budget. The runtime stage compares complete typed answers to a fresh baseline and records query timings on the selected indexes. Keep selection outputs, deployment databases and measurements outside the repository.
