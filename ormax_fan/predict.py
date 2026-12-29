#!/usr/bin/env python3
"""Standalone inference. Needs only NumPy, ormax/core.py, ormax/control.py and model.json.

CLI:     python predict.py 27.4 3            (temperature_C customers)
         python predict.py --csv readings.csv   (columns temperature,customers; time order)
Library: from predict import FanController
         ctl = FanController("artifacts/model.json")      # ONE instance per shop
         ctl.step(27.4, 3) -> dict
"""
import argparse, json, math, sys
from pathlib import Path
import numpy as np
from ormax.core import OrMax, OrdinalLogit
from ormax.control import SwitchingController

DEFAULT = Path(__file__).resolve().parent / "artifacts" / "model.json"


class FanController:
    def __init__(self, model_path=DEFAULT, **control_overrides):
        a = json.loads(Path(model_path).read_text())
        if a.get("format") != "ormax-fan/1":
            raise ValueError("unsupported model format")
        self.art = a
        if a["structure"] == "ordinal_logit":
            m = OrdinalLogit(K=a["model"]["K"])
            m.center_, m.scale_, m.params_ = (np.array(a["model"][k]) for k in ("center", "scale", "params"))
        else:
            m = OrMax.from_dict(a["model"])
        self.model, self.pwm = m, a["pwm"]
        cfg = {**a["control"], **control_overrides}
        self.noise_sd = np.array(cfg.pop("noise_sd"), float)
        self.ctl = SwitchingController(**cfg)

    def reset(self):
        """Call after a restart or a long sensor gap."""
        self.ctl.reset()

    @staticmethod
    def validate(temperature_c, customers):
        t, c = float(temperature_c), float(customers)
        if not (math.isfinite(t) and -20.0 <= t <= 60.0):
            raise ValueError(f"temperature_c outside [-20, 60] or not finite: {temperature_c!r}")
        if not (math.isfinite(c) and 0 <= c <= 10000 and c == int(c)):
            raise ValueError(f"customers must be a non-negative integer: {customers!r}")
        return t, c

    def step(self, temperature_c, customers):
        t, c = self.validate(temperature_c, customers)
        x = self.ctl.smooth([t, c])
        if isinstance(self.model, OrMax):
            q = self.model.tail_proba(x, noise_sd=self.noise_sd)[0]
            p = self.model.predict_proba(x)[0]
        else:
            p = self.model.predict_proba(x)[0]
            q = np.cumsum(p[::-1])[::-1][1:]
        level = self.ctl.decide(q)
        tr = self.art["training"]
        lo, hi = tr["temperature_range"]
        flags = []
        if not lo <= t <= hi:
            flags.append("temperature_outside_training_range")
        if c > tr["customers_range"][1]:
            flags.append("customers_outside_training_range")
        return {"fan_level": int(level), "pwm": int(self.pwm[level]),
                "level_name": self.art["levels"][str(level)],
                "probabilities": [round(float(v), 6) for v in p], "flags": flags}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("values", nargs="*", help="temperature_C customers")
    ap.add_argument("--csv")
    ap.add_argument("--model", default=str(DEFAULT))
    a = ap.parse_args()
    ctl = FanController(a.model)
    if a.csv:
        import csv
        with open(a.csv, encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                print(json.dumps(ctl.step(row["temperature"], row["customers"])))
    elif len(a.values) == 2:
        print(json.dumps(ctl.step(*a.values)))
    else:
        ap.print_help(); sys.exit(2)


if __name__ == "__main__":
    main()
