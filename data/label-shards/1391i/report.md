Shard 8–f complete. 21,944 validated UUIDs. No pending UUIDs or overlap.
Labeled 19,093. Evidence holds 2,424.
Taxonomy holds 427. Judge failures 0. Frozen holdouts 132.
Gold pooled precision 0.801, recall 0.929 across 8 checks.
Last confirmed main checkpoint `b81a82c0fadf7b9a2f7ef11c06c0691c3ba94ccf`

This continuation added 3,294 head records in batches 201–267. It labeled 2,829 UUIDs and recorded 411 evidence holds (12.5%), 54 taxonomy holds, and 0 judge failures. Evidence holds exceeded 15% after recovery in 20 batches. The table records the missing sources.

Batch 267 covers the 11 UUIDs added by closing catalog `37c9317071fb6324e5d6412491414d3547ef56fdc1f6dc98ec6fe56af3a3bc10`. It preserves the frozen batch order and dispositions for 2 removed UUIDs.

The live downloads summary refreshed during the rollout. The validator rebuilds the pinned summary from the retained request archive and verifies its recorded digest.

The pooled gate and all single-check floors passed. 3 earlier checks missed both original rules (a) and (b). The head lane completed below its next 15,000-UUID gold checkpoint. [Gold and pooled counts](pooled.json)

Shard 8–f has 13,294 head records, 8,650 tail records, 0 shared UUIDs, 0 pending UUIDs, and 132 frozen holdouts. Head batches follow descending downloads, then case-folded name and UUID.

Production uses the 1391h verified prompt and `high-confidence-siblings-v1` filter. Batches 001–003 predate mandatory evidence recovery. The 1391q ruling resumed rollout after batch 200. It requires pooled precision of at least 0.75 and recall of at least 0.90. A single check stops rollout below 0.70 precision or 0.85 recall.

The frozen catalog snapshot matches `9d021601726ee995462666d5aad50875d9f79beeba1846b1f5d02ef7adfa8496`. The live catalog advanced after batch 100. Batch 107's saved re-judgments validated after restoring the outer closing bracket.

Seed 1405 stopped the previous continuation with recall 0.890 under its 0.90 single-check floor. Production missed nine pairs within assigned subjects and Ocean science for EchogramPyPlot. [Gold comparisons](gold-002.json)

Seed 1400 yielded precision 0.790, recall 0.902, and 37/50 exact subject sets. Clears the single-check floors. [Gold receipt](gold-001.json)

Seed 1405 yielded precision 0.786, recall 0.890, and 37/50 exact subject sets. Clears the single-check floors. [Gold receipt](gold-002.json)

## Evidence holds by batch

| Batch | Evidence holds | Missing evidence classes above 15% after recovery |
| --- | ---: | --- |
| 001 | 4/50 (8.0%) | — |
| 002 | 21/50 (42.0%) | Recovery was not yet required |
| 003 | 19/50 (38.0%) | Recovery was not yet required |
| 004 | 0/50 (0.0%) | — |
| 005 | 3/50 (6.0%) | — |
| 006 | 6/50 (12.0%) | — |
| 007 | 1/50 (2.0%) | — |
| 008 | 4/50 (8.0%) | — |
| 009 | 1/50 (2.0%) | — |
| 010 | 2/50 (4.0%) | — |
| 011 | 5/50 (10.0%) | — |
| 012 | 4/50 (8.0%) | — |
| 013 | 3/50 (6.0%) | — |
| 014 | 2/50 (4.0%) | — |
| 015 | 3/50 (6.0%) | — |
| 016 | 0/50 (0.0%) | — |
| 017 | 3/50 (6.0%) | — |
| 018 | 5/50 (10.0%) | — |
| 019 | 3/50 (6.0%) | — |
| 020 | 3/50 (6.0%) | — |
| 021 | 2/50 (4.0%) | — |
| 022 | 2/50 (4.0%) | — |
| 023 | 0/50 (0.0%) | — |
| 024 | 2/50 (4.0%) | — |
| 025 | 1/50 (2.0%) | — |
| 026 | 0/50 (0.0%) | — |
| 027 | 0/50 (0.0%) | — |
| 028 | 9/50 (18.0%) | package docs index (9), wrapped readme or homepage (7) |
| 029 | 2/50 (4.0%) | — |
| 030 | 2/50 (4.0%) | — |
| 031 | 3/50 (6.0%) | — |
| 032 | 2/50 (4.0%) | — |
| 033 | 2/50 (4.0%) | — |
| 034 | 1/50 (2.0%) | — |
| 035 | 3/50 (6.0%) | — |
| 036 | 2/50 (4.0%) | — |
| 037 | 3/50 (6.0%) | — |
| 038 | 1/50 (2.0%) | — |
| 039 | 2/50 (4.0%) | — |
| 040 | 1/50 (2.0%) | — |
| 041 | 0/50 (0.0%) | — |
| 042 | 1/50 (2.0%) | — |
| 043 | 3/50 (6.0%) | — |
| 044 | 2/50 (4.0%) | — |
| 045 | 5/50 (10.0%) | — |
| 046 | 1/50 (2.0%) | — |
| 047 | 1/50 (2.0%) | — |
| 048 | 2/50 (4.0%) | — |
| 049 | 0/50 (0.0%) | — |
| 050 | 1/50 (2.0%) | — |
| 051 | 1/50 (2.0%) | — |
| 052 | 0/50 (0.0%) | — |
| 053 | 1/50 (2.0%) | — |
| 054 | 3/50 (6.0%) | — |
| 055 | 2/50 (4.0%) | — |
| 056 | 3/50 (6.0%) | — |
| 057 | 2/50 (4.0%) | — |
| 058 | 7/50 (14.0%) | — |
| 059 | 2/50 (4.0%) | — |
| 060 | 3/50 (6.0%) | — |
| 061 | 2/50 (4.0%) | — |
| 062 | 2/50 (4.0%) | — |
| 063 | 2/50 (4.0%) | — |
| 064 | 0/50 (0.0%) | — |
| 065 | 2/50 (4.0%) | — |
| 066 | 0/50 (0.0%) | — |
| 067 | 4/50 (8.0%) | — |
| 068 | 6/50 (12.0%) | — |
| 069 | 1/50 (2.0%) | — |
| 070 | 1/50 (2.0%) | — |
| 071 | 2/50 (4.0%) | — |
| 072 | 3/50 (6.0%) | — |
| 073 | 2/50 (4.0%) | — |
| 074 | 3/50 (6.0%) | — |
| 075 | 1/50 (2.0%) | — |
| 076 | 1/50 (2.0%) | — |
| 077 | 3/50 (6.0%) | — |
| 078 | 5/50 (10.0%) | — |
| 079 | 2/50 (4.0%) | — |
| 080 | 1/50 (2.0%) | — |
| 081 | 1/50 (2.0%) | — |
| 082 | 2/50 (4.0%) | — |
| 083 | 1/50 (2.0%) | — |
| 084 | 1/50 (2.0%) | — |
| 085 | 1/50 (2.0%) | — |
| 086 | 1/50 (2.0%) | — |
| 087 | 2/50 (4.0%) | — |
| 088 | 1/50 (2.0%) | — |
| 089 | 3/50 (6.0%) | — |
| 090 | 2/50 (4.0%) | — |
| 091 | 3/50 (6.0%) | — |
| 092 | 2/50 (4.0%) | — |
| 093 | 3/50 (6.0%) | — |
| 094 | 1/50 (2.0%) | — |
| 095 | 2/50 (4.0%) | — |
| 096 | 1/50 (2.0%) | — |
| 097 | 0/50 (0.0%) | — |
| 098 | 3/50 (6.0%) | — |
| 099 | 10/50 (20.0%) | package docs index (9), package readme (5), wrapped readme or homepage (2) |
| 100 | 3/50 (6.0%) | — |
| 101 | 9/50 (18.0%) | package docs index (9), package readme (8) |
| 102 | 3/50 (6.0%) | — |
| 103 | 13/50 (26.0%) | package docs index (13), package readme (12) |
| 104 | 7/50 (14.0%) | — |
| 105 | 6/50 (12.0%) | — |
| 106 | 5/50 (10.0%) | — |
| 107 | 7/50 (14.0%) | — |
| 108 | 4/50 (8.0%) | — |
| 109 | 14/50 (28.0%) | package docs index (13), package readme (13) |
| 110 | 6/50 (12.0%) | — |
| 111 | 1/50 (2.0%) | — |
| 112 | 7/50 (14.0%) | — |
| 113 | 6/50 (12.0%) | — |
| 114 | 6/50 (12.0%) | — |
| 115 | 3/50 (6.0%) | — |
| 116 | 2/50 (4.0%) | — |
| 117 | 7/50 (14.0%) | — |
| 118 | 5/50 (10.0%) | — |
| 119 | 7/50 (14.0%) | — |
| 120 | 6/50 (12.0%) | — |
| 121 | 7/50 (14.0%) | — |
| 122 | 9/50 (18.0%) | package docs index (8), package readme (7) |
| 123 | 7/50 (14.0%) | — |
| 124 | 5/50 (10.0%) | — |
| 125 | 4/50 (8.0%) | — |
| 126 | 6/50 (12.0%) | — |
| 127 | 6/50 (12.0%) | — |
| 128 | 8/50 (16.0%) | package docs index (7), package readme (5), wrapped readme or homepage (1) |
| 129 | 6/50 (12.0%) | — |
| 130 | 9/50 (18.0%) | package docs index (8), package readme (5), wrapped readme or homepage (1) |
| 131 | 7/50 (14.0%) | — |
| 132 | 8/50 (16.0%) | package docs index (7), package readme (5), wrapped readme or homepage (2) |
| 133 | 8/50 (16.0%) | package docs index (8), package readme (7), wrapped readme or homepage (1) |
| 134 | 8/50 (16.0%) | package docs index (8), package readme (6) |
| 135 | 4/50 (8.0%) | — |
| 136 | 7/50 (14.0%) | — |
| 137 | 4/50 (8.0%) | — |
| 138 | 6/50 (12.0%) | — |
| 139 | 8/50 (16.0%) | package docs index (8), package readme (4) |
| 140 | 4/50 (8.0%) | — |
| 141 | 7/50 (14.0%) | — |
| 142 | 4/50 (8.0%) | — |
| 143 | 5/50 (10.0%) | — |
| 144 | 12/50 (24.0%) | package docs index (12), package readme (12) |
| 145 | 11/50 (22.0%) | package docs index (9), package readme (6), wrapped readme or homepage (1) |
| 146 | 4/50 (8.0%) | — |
| 147 | 4/50 (8.0%) | — |
| 148 | 7/50 (14.0%) | — |
| 149 | 5/50 (10.0%) | — |
| 150 | 10/50 (20.0%) | package docs index (10), package readme (9) |
| 151 | 7/50 (14.0%) | — |
| 152 | 4/50 (8.0%) | — |
| 153 | 8/50 (16.0%) | package docs index (7), package readme (4), wrapped readme or homepage (1) |
| 154 | 7/50 (14.0%) | — |
| 155 | 4/50 (8.0%) | — |
| 156 | 8/50 (16.0%) | package docs index (8), package readme (2), wrapped readme or homepage (6) |
| 157 | 10/50 (20.0%) | package docs index (9), package readme (7), wrapped readme or homepage (1) |
| 158 | 9/50 (18.0%) | package docs index (9), package readme (6), wrapped readme or homepage (1) |
| 159 | 7/50 (14.0%) | — |
| 160 | 7/50 (14.0%) | — |
| 161 | 3/50 (6.0%) | — |
| 162 | 7/50 (14.0%) | — |
| 163 | 4/50 (8.0%) | — |
| 164 | 20/50 (40.0%) | package docs index (9), package readme (8) |
| 165 | 7/50 (14.0%) | — |
| 166 | 4/50 (8.0%) | — |
| 167 | 6/50 (12.0%) | — |
| 168 | 5/50 (10.0%) | — |
| 169 | 2/50 (4.0%) | — |
| 170 | 3/50 (6.0%) | — |
| 171 | 6/50 (12.0%) | — |
| 172 | 11/50 (22.0%) | package docs index (10), package readme (11) |
| 173 | 6/50 (12.0%) | — |
| 174 | 6/50 (12.0%) | — |
| 175 | 5/50 (10.0%) | — |
| 176 | 3/50 (6.0%) | — |
| 177 | 5/50 (10.0%) | — |
| 178 | 3/50 (6.0%) | — |
| 179 | 12/50 (24.0%) | package docs index (11), package readme (8), wrapped readme or homepage (1) |
| 180 | 4/50 (8.0%) | — |
| 181 | 7/50 (14.0%) | — |
| 182 | 6/50 (12.0%) | — |
| 183 | 8/50 (16.0%) | package docs index (8), package readme (7), wrapped readme or homepage (1) |
| 184 | 2/50 (4.0%) | — |
| 185 | 1/50 (2.0%) | — |
| 186 | 1/50 (2.0%) | — |
| 187 | 16/50 (32.0%) | package docs index (15), package readme (6) |
| 188 | 12/50 (24.0%) | package docs index (9), package readme (6), wrapped readme or homepage (1) |
| 189 | 13/50 (26.0%) | package docs index (11), package readme (10) |
| 190 | 10/50 (20.0%) | package docs index (10), package readme (9) |
| 191 | 1/50 (2.0%) | — |
| 192 | 4/50 (8.0%) | — |
| 193 | 8/50 (16.0%) | package docs index (6), package readme (5) |
| 194 | 5/50 (10.0%) | — |
| 195 | 3/50 (6.0%) | — |
| 196 | 5/50 (10.0%) | — |
| 197 | 4/50 (8.0%) | — |
| 198 | 3/50 (6.0%) | — |
| 199 | 4/50 (8.0%) | — |
| 200 | 10/50 (20.0%) | package docs index (10), package readme (8) |
| 201 | 5/50 (10.0%) | — |
| 202 | 0/50 (0.0%) | — |
| 203 | 1/50 (2.0%) | — |
| 204 | 2/50 (4.0%) | — |
| 205 | 7/50 (14.0%) | — |
| 206 | 0/50 (0.0%) | — |
| 207 | 2/50 (4.0%) | — |
| 208 | 5/50 (10.0%) | — |
| 209 | 3/50 (6.0%) | — |
| 210 | 8/50 (16.0%) | package docs index (7), package readme (6), wrapped readme or homepage (1) |
| 211 | 5/50 (10.0%) | — |
| 212 | 2/50 (4.0%) | — |
| 213 | 10/50 (20.0%) | package docs index (6), package readme (3) |
| 214 | 8/50 (16.0%) | package docs index (8), package readme (7) |
| 215 | 4/50 (8.0%) | — |
| 216 | 4/50 (8.0%) | — |
| 217 | 7/50 (14.0%) | — |
| 218 | 4/50 (8.0%) | — |
| 219 | 6/50 (12.0%) | — |
| 220 | 3/50 (6.0%) | — |
| 221 | 8/50 (16.0%) | package docs index (7), package readme (3), wrapped readme or homepage (1) |
| 222 | 7/50 (14.0%) | — |
| 223 | 2/50 (4.0%) | — |
| 224 | 18/50 (36.0%) | package docs index (18), package readme (10), wrapped readme or homepage (7) |
| 225 | 4/50 (8.0%) | — |
| 226 | 4/50 (8.0%) | — |
| 227 | 7/50 (14.0%) | — |
| 228 | 10/50 (20.0%) | package docs index (7), package readme (6) |
| 229 | 3/50 (6.0%) | — |
| 230 | 6/50 (12.0%) | — |
| 231 | 7/50 (14.0%) | — |
| 232 | 10/50 (20.0%) | package docs index (10), package readme (7) |
| 233 | 2/50 (4.0%) | — |
| 234 | 6/50 (12.0%) | — |
| 235 | 9/50 (18.0%) | package docs index (9), package readme (8) |
| 236 | 5/50 (10.0%) | — |
| 237 | 7/50 (14.0%) | — |
| 238 | 8/50 (16.0%) | package docs index (8), package readme (6), wrapped readme or homepage (2) |
| 239 | 5/50 (10.0%) | — |
| 240 | 8/50 (16.0%) | package docs index (7), package readme (7) |
| 241 | 5/50 (10.0%) | — |
| 242 | 5/50 (10.0%) | — |
| 243 | 10/50 (20.0%) | package docs index (7), package readme (6) |
| 244 | 1/50 (2.0%) | — |
| 245 | 12/50 (24.0%) | package docs index (12), package readme (10) |
| 246 | 12/50 (24.0%) | package docs index (9), package readme (8) |
| 247 | 9/50 (18.0%) | package docs index (7), package readme (5) |
| 248 | 11/50 (22.0%) | package docs index (11), package readme (8) |
| 249 | 6/50 (12.0%) | — |
| 250 | 11/50 (22.0%) | package docs index (11), package readme (10) |
| 251 | 7/50 (14.0%) | — |
| 252 | 10/50 (20.0%) | package docs index (9), package readme (7), wrapped readme or homepage (1) |
| 253 | 7/50 (14.0%) | — |
| 254 | 4/50 (8.0%) | — |
| 255 | 7/50 (14.0%) | — |
| 256 | 5/50 (10.0%) | — |
| 257 | 6/50 (12.0%) | — |
| 258 | 7/50 (14.0%) | — |
| 259 | 7/50 (14.0%) | — |
| 260 | 8/50 (16.0%) | package docs index (8), package readme (2), wrapped readme or homepage (6) |
| 261 | 13/50 (26.0%) | package docs index (13), package readme (2), wrapped readme or homepage (11) |
| 262 | 6/50 (12.0%) | — |
| 263 | 3/50 (6.0%) | — |
| 264 | 6/50 (12.0%) | — |
| 265 | 5/50 (10.0%) | — |
| 266 | 5/33 (15.2%) | package docs index (5), package readme (5) |
| 267 | 1/11 (9.1%) | — |

Pooled precision 0.801, recall 0.929 over 400 UUIDs across 8 fresh checks. Production matched 658 pairs, added 163, and missed 50. [Pooled counts](pooled.json)
