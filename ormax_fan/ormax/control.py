"""Switching-cost-aware decision layer and the reference controllers."""
import numpy as np


class SwitchingController:
    """a_t = argmin_a  sum_y p_t(y)[c_o (a-y)+ + c_u (y-a)+]  +  lam*|a - a_{t-1}|.

    The objective is discrete-convex in a, so with q_k = P(Y*>=k):
        step up   a->a+1  iff q_{a+1} > (c_o + lam)/(c_o + c_u)
        step down a->a-1  iff q_a     < (c_o - lam)/(c_o + c_u)
    q_k comes from the model with sensor noise marginalised out. Optional
    exponential smoothing (alpha=1: none) and minimum dwell (steps)."""

    def __init__(self, cost_under=1.0, cost_over=1.0, lam=0.5, alpha=1.0, min_dwell=0):
        self.cu, self.co, self.lam, self.alpha, self.min_dwell = cost_under, cost_over, lam, alpha, int(min_dwell)
        if not (0 <= lam < min(cost_under, cost_over)):
            raise ValueError("need 0 <= lam < min(cost_under, cost_over)")
        self.reset()

    def reset(self):
        self.level, self.age, self.x = None, 0, None

    def smooth(self, x):
        x = np.asarray(x, float)
        self.x = x if self.x is None else self.alpha * x + (1 - self.alpha) * self.x
        return self.x

    def decide(self, q):
        """q: array (K-1,) of tail probabilities, non-increasing."""
        tot = self.co + self.cu
        if self.level is None:                       # cold start: no switching term
            self.level = int((q > self.co / tot).sum()); self.age = 0
            return self.level
        self.age += 1
        if self.age < self.min_dwell:
            return self.level
        a = self.level
        while a < len(q) and q[a] > (self.co + self.lam) / tot:
            a += 1
        if a == self.level:
            while a > 0 and q[a - 1] < (self.co - self.lam) / tot:
                a -= 1
        if a != self.level:
            self.level, self.age = a, 0
        return a


def rule_level(T, c, th=(25.0, 30.0, 3.0, 6.0)):
    t1, t2, c1, c2 = th
    return np.maximum((T >= t1).astype(int) + (T >= t2), (c >= c1).astype(int) + (c >= c2))


class DeadbandRule:
    """Strong classical baseline: the exact rule with per-input hysteresis half-widths,
    optional exponential smoothing and minimum dwell."""
    def __init__(self, th=(25.0, 30.0, 3.0, 6.0), hT=0.0, hc=0.0, alpha=1.0, min_dwell=0):
        self.th, self.hT, self.hc, self.alpha, self.min_dwell = th, hT, hc, alpha, int(min_dwell)
        self.reset()

    def reset(self):
        self.level, self.age, self.x = None, 0, None

    def step(self, T, c):
        v = np.array([T, c], float)
        self.x = v if self.x is None else self.alpha * v + (1 - self.alpha) * self.x
        T, c = self.x
        t1, t2, c1, c2 = self.th
        c1, c2 = c1 - 0.5, c2 - 0.5                   # integer thresholds -> midpoints
        lvl = lambda dT, dc: max(int(T >= t1 + dT) + int(T >= t2 + dT), int(c >= c1 + dc) + int(c >= c2 + dc))
        if self.level is None:
            self.level = int(lvl(0, 0)); return self.level
        self.age += 1
        if self.age < self.min_dwell:
            return self.level
        up, down = int(lvl(self.hT, self.hc)), int(lvl(-self.hT, -self.hc))
        new = up if up > self.level else (down if down < self.level else self.level)
        if new != self.level:
            self.level, self.age = new, 0
        return self.level
