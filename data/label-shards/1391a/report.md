Labeled — 995
Insufficient evidence — 0
Pending taxonomy — 5
Spot-check agreement — 24/50 exact subject sets (48%)
Last pushed batch commit — f5add6dcad3ae6b731d8479a5b22c808214d93c2

Stopped at the 60% cutoff. Five validated batches cover 1,000 of 21,134 pending lane A UUIDs. The other 20,134 remain in the queue. The five taxonomy holds cover input-device support.

Astra independently graded 50 labeled UUIDs sampled with Python seed 1391. Exact pair sets matched for 18 of 50. Of the individual pairs, 67 matched, four appeared only in lane A, and 66 appeared only in Astra. Pair agreement across the union was 48.9%.

The largest gap was missing secondary capabilities. Trajectories exports interpolation and implements Tables.jl. Avro also documents a Tables.jl interface. The JLL reviews missed wrapped capabilities such as HYPRE parallel execution and GSL histogram and distribution tools. Domain-first judgments also missed documented computational methods, including Surrogates interpolation and Gaussian process models. Some differences reflect overlap between taxonomy pairs and require adjudication.

The next discriminating fix is to inventory capabilities from package-local docs, exports, and exact wrapped products, then judge each candidate separately. Adjudicate the frozen discrepancies to distinguish confirmed omissions from incidental integrations and overlapping taxonomy pairs. Test the revised procedure on a fresh blind 50 before resuming the queue. The frozen score remains the stop decision.
