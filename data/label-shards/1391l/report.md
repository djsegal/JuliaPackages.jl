Labeled 7,371
Insufficient evidence 1,115
Pending taxonomy 164; judge failed 0
Gold checks 1
Last confirmed main checkpoint `306d7b573e70f2081b7edc15d5ef1093f2eb81eb`

Shard rollout complete for all UUIDs in the frozen production queue.

Shard 8–f has 8,650 tail records, 13,283 head records, 0 shared UUIDs, 0 pending UUIDs, and 132 frozen holdouts. The tail queue reverses the head lane's ordering.

Production uses the 1391h verified prompt and `high-confidence-siblings-v1` filter.

Seed 1404 yielded precision 0.804, recall 0.957, and 39/50 exact subject sets. Decision pass. [Gold receipt](gold-001.json)

## Input provenance and validation

The live catalog and downloads files changed during rollout. Restarts used the catalog archive with the original SHA-256 and the identical queue plans saved by 1391i and 1391j. Both lanes validated against that frozen order. The head lane landed the final 33 UUIDs while the tail read was in flight. The post-read merge pull dropped those 33 from the tail output.

The runner update extracted the same transcript reader into a separate function. Its effective reader body, prompt hash, citation parser, and filter matched the verification commit. Batch 096's recovered reply needed its closing array bracket. Batch 156 reused a complete reply after the reader stalled during exit. Batch 169 retried after a capacity error produced an empty reply.

The final audit checked 16,772 tail citation references against their own UUID packets and verified fetch receipts for all 1,115 tail evidence holds. It also recomputed the gold consensus and score from the three frozen grades.

## Evidence holds by batch

| Batch | Evidence holds | Missing evidence classes above 15% after recovery |
| --- | ---: | --- |
| 001 | 10/50 (20.0%) | package docs index (8), package readme (5), wrapped readme or homepage (1) |
| 002 | 4/50 (8.0%) | — |
| 003 | 4/50 (8.0%) | — |
| 004 | 5/50 (10.0%) | — |
| 005 | 11/50 (22.0%) | package docs index (9), package readme (8) |
| 006 | 3/50 (6.0%) | — |
| 007 | 5/50 (10.0%) | — |
| 008 | 5/50 (10.0%) | — |
| 009 | 2/50 (4.0%) | — |
| 010 | 15/50 (30.0%) | package docs index (14), package readme (12), wrapped readme or homepage (2) |
| 011 | 6/50 (12.0%) | — |
| 012 | 4/50 (8.0%) | — |
| 013 | 3/50 (6.0%) | — |
| 014 | 4/50 (8.0%) | — |
| 015 | 5/50 (10.0%) | — |
| 016 | 7/50 (14.0%) | — |
| 017 | 4/50 (8.0%) | — |
| 018 | 7/50 (14.0%) | — |
| 019 | 5/50 (10.0%) | — |
| 020 | 6/50 (12.0%) | — |
| 021 | 6/50 (12.0%) | — |
| 022 | 7/50 (14.0%) | — |
| 023 | 4/50 (8.0%) | — |
| 024 | 7/50 (14.0%) | — |
| 025 | 4/50 (8.0%) | — |
| 026 | 8/50 (16.0%) | package docs index (8), package readme (6) |
| 027 | 5/50 (10.0%) | — |
| 028 | 4/50 (8.0%) | — |
| 029 | 4/50 (8.0%) | — |
| 030 | 2/50 (4.0%) | — |
| 031 | 4/50 (8.0%) | — |
| 032 | 17/50 (34.0%) | package docs index (15), package readme (13), wrapped readme or homepage (1) |
| 033 | 35/50 (70.0%) | package docs index (33), package readme (28) |
| 034 | 25/50 (50.0%) | package docs index (22), package readme (11) |
| 035 | 8/50 (16.0%) | package docs index (7), package readme (5) |
| 036 | 4/50 (8.0%) | — |
| 037 | 8/50 (16.0%) | package docs index (2), package readme (2) |
| 038 | 4/50 (8.0%) | — |
| 039 | 4/50 (8.0%) | — |
| 040 | 2/50 (4.0%) | — |
| 041 | 3/50 (6.0%) | — |
| 042 | 6/50 (12.0%) | — |
| 043 | 4/50 (8.0%) | — |
| 044 | 5/50 (10.0%) | — |
| 045 | 6/50 (12.0%) | — |
| 046 | 10/50 (20.0%) | package docs index (10), package readme (5) |
| 047 | 7/50 (14.0%) | — |
| 048 | 9/50 (18.0%) | package docs index (9), package readme (8), wrapped readme or homepage (1) |
| 049 | 6/50 (12.0%) | — |
| 050 | 7/50 (14.0%) | — |
| 051 | 5/50 (10.0%) | — |
| 052 | 5/50 (10.0%) | — |
| 053 | 9/50 (18.0%) | package docs index (8), package readme (6) |
| 054 | 4/50 (8.0%) | — |
| 055 | 14/50 (28.0%) | package docs index (11), package readme (9) |
| 056 | 5/50 (10.0%) | — |
| 057 | 5/50 (10.0%) | — |
| 058 | 6/50 (12.0%) | — |
| 059 | 4/50 (8.0%) | — |
| 060 | 5/50 (10.0%) | — |
| 061 | 4/50 (8.0%) | — |
| 062 | 5/50 (10.0%) | — |
| 063 | 0/50 (0.0%) | — |
| 064 | 3/50 (6.0%) | — |
| 065 | 7/50 (14.0%) | — |
| 066 | 1/50 (2.0%) | — |
| 067 | 1/50 (2.0%) | — |
| 068 | 6/50 (12.0%) | — |
| 069 | 3/50 (6.0%) | — |
| 070 | 3/50 (6.0%) | — |
| 071 | 5/50 (10.0%) | — |
| 072 | 8/50 (16.0%) | package docs index (7), package readme (4), wrapped readme or homepage (1) |
| 073 | 6/50 (12.0%) | — |
| 074 | 9/50 (18.0%) | package docs index (8), package readme (4), wrapped readme or homepage (1) |
| 075 | 5/50 (10.0%) | — |
| 076 | 7/50 (14.0%) | — |
| 077 | 4/50 (8.0%) | — |
| 078 | 6/50 (12.0%) | — |
| 079 | 8/50 (16.0%) | package docs index (8), package readme (5), wrapped readme or homepage (1) |
| 080 | 4/50 (8.0%) | — |
| 081 | 4/50 (8.0%) | — |
| 082 | 4/50 (8.0%) | — |
| 083 | 9/50 (18.0%) | package docs index (8), package readme (6) |
| 084 | 7/50 (14.0%) | — |
| 085 | 4/50 (8.0%) | — |
| 086 | 5/50 (10.0%) | — |
| 087 | 4/50 (8.0%) | — |
| 088 | 1/50 (2.0%) | — |
| 089 | 2/50 (4.0%) | — |
| 090 | 6/50 (12.0%) | — |
| 091 | 4/50 (8.0%) | — |
| 092 | 8/50 (16.0%) | package docs index (7), package readme (7) |
| 093 | 7/50 (14.0%) | — |
| 094 | 8/50 (16.0%) | package docs index (6), package readme (4), wrapped readme or homepage (1) |
| 095 | 8/50 (16.0%) | package docs index (6), package readme (5) |
| 096 | 5/50 (10.0%) | — |
| 097 | 9/50 (18.0%) | package docs index (7), package readme (7) |
| 098 | 12/50 (24.0%) | package docs index (11), package readme (11), wrapped readme or homepage (1) |
| 099 | 3/50 (6.0%) | — |
| 100 | 0/50 (0.0%) | — |
| 101 | 9/50 (18.0%) | package docs index (9), package readme (9) |
| 102 | 2/50 (4.0%) | — |
| 103 | 5/50 (10.0%) | — |
| 104 | 12/50 (24.0%) | package docs index (10), package readme (9), wrapped readme or homepage (1) |
| 105 | 2/50 (4.0%) | — |
| 106 | 5/50 (10.0%) | — |
| 107 | 2/50 (4.0%) | — |
| 108 | 8/50 (16.0%) | package docs index (6), package readme (6) |
| 109 | 5/50 (10.0%) | — |
| 110 | 7/50 (14.0%) | — |
| 111 | 8/50 (16.0%) | package docs index (6), package readme (5) |
| 112 | 15/50 (30.0%) | package docs index (11), package readme (9) |
| 113 | 8/50 (16.0%) | package docs index (8), package readme (8) |
| 114 | 6/50 (12.0%) | — |
| 115 | 4/50 (8.0%) | — |
| 116 | 1/50 (2.0%) | — |
| 117 | 10/50 (20.0%) | package docs index (8), package readme (6) |
| 118 | 4/50 (8.0%) | — |
| 119 | 13/50 (26.0%) | package docs index (12), package readme (11) |
| 120 | 5/50 (10.0%) | — |
| 121 | 4/50 (8.0%) | — |
| 122 | 6/50 (12.0%) | — |
| 123 | 11/50 (22.0%) | package docs index (10), package readme (7) |
| 124 | 16/50 (32.0%) | package docs index (16), package readme (10), wrapped readme or homepage (2) |
| 125 | 4/50 (8.0%) | — |
| 126 | 4/50 (8.0%) | — |
| 127 | 6/50 (12.0%) | — |
| 128 | 10/50 (20.0%) | package docs index (10), package readme (4), wrapped readme or homepage (4) |
| 129 | 10/50 (20.0%) | package docs index (10), package readme (9) |
| 130 | 10/50 (20.0%) | package docs index (5), package readme (3) |
| 131 | 2/50 (4.0%) | — |
| 132 | 5/50 (10.0%) | — |
| 133 | 2/50 (4.0%) | — |
| 134 | 7/50 (14.0%) | — |
| 135 | 4/50 (8.0%) | — |
| 136 | 7/50 (14.0%) | — |
| 137 | 4/50 (8.0%) | — |
| 138 | 13/50 (26.0%) | package docs index (10), package readme (8) |
| 139 | 6/50 (12.0%) | — |
| 140 | 6/50 (12.0%) | — |
| 141 | 8/50 (16.0%) | package docs index (8), package readme (2), wrapped readme or homepage (4) |
| 142 | 1/50 (2.0%) | — |
| 143 | 17/50 (34.0%) | package docs index (13), package readme (5) |
| 144 | 30/50 (60.0%) | package docs index (25), package readme (14) |
| 145 | 11/50 (22.0%) | package docs index (7), package readme (3) |
| 146 | 18/50 (36.0%) | package docs index (14), package readme (8) |
| 147 | 11/50 (22.0%) | package docs index (10), package readme (8), wrapped readme or homepage (1) |
| 148 | 4/50 (8.0%) | — |
| 149 | 7/50 (14.0%) | — |
| 150 | 3/50 (6.0%) | — |
| 151 | 5/50 (10.0%) | — |
| 152 | 7/50 (14.0%) | — |
| 153 | 10/50 (20.0%) | package docs index (10), package readme (8) |
| 154 | 7/50 (14.0%) | — |
| 155 | 5/50 (10.0%) | — |
| 156 | 9/50 (18.0%) | package docs index (7), package readme (7) |
| 157 | 5/50 (10.0%) | — |
| 158 | 6/50 (12.0%) | — |
| 159 | 3/50 (6.0%) | — |
| 160 | 5/50 (10.0%) | — |
| 161 | 3/50 (6.0%) | — |
| 162 | 6/50 (12.0%) | — |
| 163 | 4/50 (8.0%) | — |
| 164 | 7/50 (14.0%) | — |
| 165 | 5/50 (10.0%) | — |
| 166 | 8/50 (16.0%) | package docs index (6), package readme (5) |
| 167 | 7/50 (14.0%) | — |
| 168 | 4/50 (8.0%) | — |
| 169 | 4/50 (8.0%) | — |
| 170 | 6/50 (12.0%) | — |
| 171 | 5/50 (10.0%) | — |
| 172 | 4/50 (8.0%) | — |
| 173 | 5/50 (10.0%) | — |
