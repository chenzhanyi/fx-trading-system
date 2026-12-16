from fx.backtest.strategy import Close, Open
from fx.backtest.symbol_info import point_size


DEFAULTS = {"distance": 16}
RANGES = {"distance": (15, 17)}


class Strategy:
    title = "合成生命週期練習"

    def __init__(self, **params):
        self.params = {**DEFAULTS, **params}
        distance = self.params["distance"]
        low, high = RANGES["distance"]
        if type(distance) is not int or not low <= distance <= high:
            raise ValueError("止損距離不在範圍內")

    def on_bar(self, ctx):
        # [X1] At the next M5 decision close the entire position.
        if ctx.position is not None:
            return Close("持有一根")
        # [E1] On even ten-minute boundaries open a long position.
        if ctx.now.minute % 10 == 0:
            bid = ctx.bars("M5", 1)["bid_close"].iloc[-1]
            # [S1] Price the stop from the last observable bid.
            return Open("long", stop=ctx.round_price(bid - self.params["distance"] * point_size(ctx.symbol)))
        return None
