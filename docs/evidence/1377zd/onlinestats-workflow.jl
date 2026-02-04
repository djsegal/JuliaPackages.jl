using OnlineStats

observations = (1.0, 2.0, 3.0, 4.0)
running = Series(Mean(), Variance())
for observation in observations
    fit!(running, observation)
end

batch = Series(Mean(), Variance())
fit!(batch, collect(observations))

average, variance = value(running)
@assert nobs(running) == length(observations)
@assert average ≈ 2.5
@assert variance ≈ 5 / 3
@assert all(isapprox.(value(batch), value(running)))
println("observations=", nobs(running), " mean=", average, " variance=", variance)
