import bot
def test_momentum_flat():
    assert bot.momentum([100.0]*20) == 0.0
def test_momentum_up():
    assert bot.momentum([100.0+i for i in range(20)]) > 0
def test_day_decision():
    assert bot.day_decision(0.05) == "bank"
    assert bot.day_decision(-0.05) == "stop"
    assert bot.day_decision(0.0) == "trade"
def test_target_capped():
    assert abs(bot.target_fraction(0.05, 0.001)) <= bot.PER_SYMBOL_CAP + 1e-9
