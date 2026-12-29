"""OrMax core: cumulative-link ordinal logistic regression and its noisy-MAX modification.

Only NumPy is required (training and inference). No autograd, no external optimiser.

Notation: x in R^d (already oriented so that larger means "more cooling"),
z = (x - center) / scale, levels y in {0..K-1}, tail index k = 1..K-1.
"""
from __future__ import annotations
import numpy as np

TINY = 1e-12


def sigmoid(t):
    return 0.5 * (1.0 + np.tanh(0.5 * np.clip(t, -60, 60)))


def newton_minimise(fg, p0, max_iter=100, tol=1e-6):
    """Damped Newton with Armijo backtracking. fg(p) -> (value, gradient).
    The Hessian is the central difference of the analytic gradient (few parameters)."""
    p = np.array(p0, float)
    f, g = fg(p)
    mu = 1e-3
    for _ in range(max_iter):
        if np.max(np.abs(g)) < tol:
            break
        H = hessian(fg, p)
        w, V = np.linalg.eigh(H)
        w = np.maximum(np.abs(w), mu)              # saddle-free modification
        step = -V @ ((V.T @ g) / w)
        n = np.linalg.norm(step)
        if n > 3.0:                                 # trust-region style cap
            step *= 3.0 / n
        t = 1.0
        while t > 1e-8:
            f_new, g_new = fg(p + t * step)
            if np.isfinite(f_new) and f_new <= f + 1e-4 * t * (g @ step):
                break
            t *= 0.5
        else:
            break
        done = abs(f - f_new) < 1e-10 * (1 + abs(f))
        p, f, g = p + t * step, f_new, g_new
        if done:
            break
    return p, f


def hessian(fg, p, h=1e-5):
    n = len(p)
    H = np.empty((n, n))
    for i in range(n):
        e = np.zeros(n); e[i] = h
        H[i] = (fg(p + e)[1] - fg(p - e)[1]) / (2 * h)
    return 0.5 * (H + H.T)


def _standardiser(X, center, scale):
    c = X.mean(0) if center is None else np.asarray(center, float)
    s = X.std(0) if scale is None else np.asarray(scale, float)
    return c, np.where(s > 0, s, 1.0)


def noise_matrix(kind, eps, K):
    """M[observed, true] and dM/deps. 'uniform': lapse to any level.
    'adjacent': slip to a neighbouring level (end levels have one neighbour)."""
    if kind == "uniform":
        R = np.full((K, K), 1.0 / K)
    else:
        R = np.zeros((K, K))
        for v in range(K):
            nb = [u for u in (v - 1, v + 1) if 0 <= u < K]
            R[nb, v] = 1.0 / len(nb)
    return (1 - eps) * np.eye(K) + eps * R, R - np.eye(K)


def tail_to_proba(Q):
    """Q[:,k-1] = P(Y>=k), non-increasing in k  ->  P(Y=y)."""
    n = len(Q)
    full = np.hstack([np.ones((n, 1)), Q, np.zeros((n, 1))])
    return np.clip(full[:, :-1] - full[:, 1:], 0.0, 1.0)


class _Base:
    """Shared decision rules."""
    def predict_proba(self, X):
        raise NotImplementedError

    def predict(self, X, cost_under=1.0, cost_over=1.0):
        """Bayes action under cost c_o*(a-y)+ + c_u*(y-a)+ : the quantile
        a* = #{k : P(Y>=k) > c_o/(c_o+c_u)}."""
        P = self.predict_proba(X)
        tail = np.cumsum(P[:, ::-1], axis=1)[:, ::-1][:, 1:]
        return (tail > cost_over / (cost_over + cost_under)).sum(1)


def log_evidence(model):
    """Laplace approximation of log p(D | structure) at the MAP of a fitted model that
    has a PROPER Gaussian prior (mean, sd): -loss - sum log sd - 0.5 log|H|."""
    d = model._Z.shape[1]
    _, sd = model.prior if model.prior is not None else model.default_prior(d)
    H = hessian(lambda p: model.nll(p, model._Z, model._y), model.params_)
    w = np.maximum(np.linalg.eigvalsh(H), 1.0 / np.max(sd) ** 2)
    return -model.loss_ - np.sum(np.log(sd)) - 0.5 * np.sum(np.log(w))


def select_structure(candidates, X, y):
    """Fit each candidate and return (best name, fitted models, posterior probabilities)."""
    fitted = {k: m.fit(X, y) for k, m in candidates.items()}
    le = np.array([log_evidence(m) for m in fitted.values()])
    w = np.exp(le - le.max()); w /= w.sum()
    return list(fitted)[int(np.argmax(w))], fitted, dict(zip(fitted, w))


class OrdinalLogit(_Base):
    """Foundational algorithm (McCullagh 1980): P(Y>=k|x) = sigmoid(w'z - b_k),
    b_1 < ... < b_{K-1}, via b_1 = a, b_k = b_{k-1} + exp(delta_k).
    Parameters p = [w (d), a, delta (K-2)]."""
    def __init__(self, K=3, l2=1e-4, center=None, scale=None, prior=None):
        self.K, self.l2, self.center, self.scale, self.prior = K, l2, center, scale, prior

    def default_prior(self, d):
        """Used only for evidence comparison / population fitting."""
        n = d + 1 + self.K - 2
        return np.zeros(n), np.full(n, 5.0)

    def _unpack(self, p, d):
        w = p[:d]
        gaps = np.exp(np.clip(p[d + 1:], -20, 8))
        b = p[d] + np.concatenate([[0.0], np.cumsum(gaps)])
        return w, b, gaps

    def nll(self, p, Z, y):
        n, d = Z.shape
        K = self.K
        w, b, gaps = self._unpack(p, d)
        Q = sigmoid((Z @ w)[:, None] - b)                      # n x (K-1)
        full = np.hstack([np.ones((n, 1)), Q, np.zeros((n, 1))])
        r = np.arange(n)
        py = np.maximum(full[r, y] - full[r, y + 1], TINY)
        f = -np.log(py).sum()
        dQ = np.zeros((n, K + 1))                              # d f / d full
        dQ[r, y] += -1.0 / py
        dQ[r, y + 1] += 1.0 / py
        G = dQ[:, 1:K] * Q * (1 - Q)                           # d f / d eta
        gw = Z.T @ G.sum(1)
        gb = -G.sum(0)                                         # d f / d b_k
        ga = gb.sum()
        gd = np.array([gaps[m] * gb[m + 1:].sum() for m in range(K - 2)])
        g = np.concatenate([gw, [ga], gd])
        mean, sd = self.prior if self.prior is not None else (np.zeros_like(p), None)
        prec = np.full_like(p, self.l2) if sd is None else 1.0 / sd ** 2
        f += 0.5 * np.sum(prec * (p - mean) ** 2)
        return f, g + prec * (p - mean)

    def fit(self, X, y):
        X, y = np.asarray(X, float), np.asarray(y, int)
        self.center_, self.scale_ = _standardiser(X, self.center, self.scale)
        Z = (X - self.center_) / self.scale_
        d = Z.shape[1]
        p0 = np.concatenate([np.ones(d), [-0.5], np.zeros(self.K - 2)])
        if self.prior is not None:
            p0 = self.prior[0].copy()
        self.params_, self.loss_ = newton_minimise(lambda p: self.nll(p, Z, y), p0)
        self._Z, self._y = Z, y
        return self

    def predict_proba(self, X):
        Z = (np.atleast_2d(np.asarray(X, float)) - self.center_) / self.scale_
        w, b, _ = self._unpack(self.params_, Z.shape[1])
        return tail_to_proba(sigmoid((Z @ w)[:, None] - b))


class OrMax(_Base):
    """Ordinal noisy-MAX with logistic threshold mechanisms.

    Each input j drives a latent demand level M_j in {0..K-1} with
        P(M_j >= k | z_j) = sigmoid((z_j - theta_jk) / s_j),
    the fan level is Y* = max_j M_j (independent M_j given x), hence
        P(Y* < k | x) = prod_j [1 - sigmoid((z_j - theta_jk)/s_j)],
    and observed labels pass through a lapse channel
        P(Y=y) = (1-eps) P(Y*=y) + eps/K.

    theta_j1 = a_j, theta_jk = theta_j,k-1 + exp(delta_jk), s_j = exp(r_j),
    eps = 0.5*sigmoid(e).  p = [a_j, delta_j.., r_j] for j=1..d, then e.
    """
    def __init__(self, K=3, lapse=True, shared_scale=False, center=None, scale=None,
                 prior=None, n_starts=4, seed=0, channel="uniform"):
        self.K, self.lapse, self.shared_scale = K, lapse, shared_scale
        self.channel = channel
        self.center, self.scale, self.prior = center, scale, prior
        self.n_starts, self.seed = n_starts, seed

    # ---- parameterisation -------------------------------------------------
    def default_prior(self, d):
        m, s = [], []
        for _ in range(d):
            m += [0.0] + [0.0] * (self.K - 2) + [np.log(0.15)]
            s += [3.0] + [1.5] * (self.K - 2) + [2.0]
        m += [-5.0]; s += [2.0]
        return np.array(m), np.array(s)

    def _unpack(self, p, d):
        K = self.K
        B = p[:-1].reshape(d, K)                      # [a, delta_2..delta_{K-1}, r]
        gaps = np.exp(np.clip(B[:, 1:K - 1], -20, 8))
        theta = B[:, :1] + np.hstack([np.zeros((d, 1)), np.cumsum(gaps, axis=1)])
        r = B[:, K - 1]
        if self.shared_scale:
            r = np.full(d, r.mean())
        s = np.exp(np.clip(r, -6, 3))
        eps = 0.5 * sigmoid(p[-1]) if self.lapse else 0.0
        return theta, s, eps, gaps

    # ---- likelihood and analytic gradient ----------------------------------
    def nll(self, p, Z, y):
        n, d = Z.shape
        K = self.K
        theta, s, eps, gaps = self._unpack(p, d)
        U = (Z[:, :, None] - theta[None]) / s[None, :, None]      # n x d x (K-1)
        S = sigmoid(U)
        log_not = -np.logaddexp(0.0, np.clip(U, -500, 500))       # log(1-S)
        F = np.exp(log_not.sum(1))                                # P(Y*<k)
        full = np.hstack([np.zeros((n, 1)), F, np.ones((n, 1))])  # CDF at -1..K-1
        r = np.arange(n)
        Pstar = np.clip(np.diff(full, axis=1), 0.0, 1.0)          # n x K
        M, dM = noise_matrix(self.channel, eps, K)
        py = np.maximum((Pstar * M[y]).sum(1), TINY)
        f = -np.log(py).sum()
        C = -M[y] / py[:, None]                                   # d f / d Pstar
        dfull = np.zeros((n, K + 1))
        dfull[:, 1:] += C
        dfull[:, :-1] -= C
        dF = dfull[:, 1:K]                                        # n x (K-1)
        # dF/du_jk = -F_k * S_jk
        G = -(dF * F)[:, None, :] * S                             # d f / d u
        g_theta = (-G / s[None, :, None]).sum(0)                  # d x (K-1)
        g_r = (-G * U).sum((0, 2))
        if self.shared_scale:
            g_r = np.full(d, g_r.mean())
        gB = np.zeros((d, K))
        gB[:, 0] = g_theta.sum(1)
        for m in range(K - 2):
            gB[:, 1 + m] = gaps[:, m] * g_theta[:, m + 1:].sum(1)
        gB[:, K - 1] = g_r
        if self.lapse:
            q = sigmoid(p[-1])
            ge = np.sum(-(1.0 / py) * (Pstar * dM[y]).sum(1)) * 0.5 * q * (1 - q)
        else:
            ge = 0.0
        g = np.concatenate([gB.ravel(), [ge]])
        mean, sd = self.prior if self.prior is not None else self.default_prior(d)
        f += 0.5 * np.sum(((p - mean) / sd) ** 2)
        return f, g + (p - mean) / sd ** 2

    def _inits(self, Z, y):
        d, K = Z.shape[1], self.K
        rng = np.random.default_rng(self.seed)
        mean, _ = self.prior if self.prior is not None else self.default_prior(d)
        starts = [mean.copy()] if self.prior is not None else []
        # data-driven start: best single-input split point for each tail event
        B = np.zeros((d, K))
        for j in range(d):
            th = []
            order = np.argsort(Z[:, j], kind="stable")
            zs = Z[order, j]
            for k in range(1, K):
                t = (y[order] >= k).astype(float)
                # split maximising purity of the "above" side (OR-compatible)
                above = np.cumsum(t[::-1])[::-1]
                cnt = np.arange(len(t), 0, -1)
                base = t.mean()
                gain = above - base * cnt
                i = int(np.argmax(gain))
                th.append(zs[i] if i == 0 else 0.5 * (zs[i] + zs[i - 1]))
            th = np.maximum.accumulate(th)
            B[j, 0] = th[0]
            B[j, 1:K - 1] = np.log(np.maximum(np.diff(th), 0.05))
            B[j, K - 1] = np.log(0.1)
        starts.append(np.concatenate([B.ravel(), [-5.0]]))
        while len(starts) < self.n_starts:
            B = np.zeros((d, K))
            B[:, 0] = rng.uniform(-1.0, 1.0, d)
            B[:, 1:K - 1] = np.log(rng.uniform(0.2, 1.5, (d, K - 2)))
            B[:, K - 1] = np.log(rng.uniform(0.05, 0.5, d))
            starts.append(np.concatenate([B.ravel(), [-5.0]]))
        return starts[: max(self.n_starts, 1)]

    def fit(self, X, y):
        X, y = np.asarray(X, float), np.asarray(y, int)
        self.center_, self.scale_ = _standardiser(X, self.center, self.scale)
        Z = (X - self.center_) / self.scale_
        fg = lambda p: self.nll(p, Z, y)
        best = None
        for p0 in self._inits(Z, y):
            p, f = newton_minimise(fg, p0)
            if best is None or f < best[1]:
                best = (p, f)
        self.params_, self.loss_ = best
        self._Z, self._y = Z, y
        return self

    # ---- inference --------------------------------------------------------
    def thresholds(self):
        """(theta [d,K-1] and softness s [d]) in original input units; lapse."""
        theta, s, eps, _ = self._unpack(self.params_, len(self.center_))
        return (theta * self.scale_[:, None] + self.center_[:, None],
                s * self.scale_, float(eps))

    def tail_proba(self, X, noise_sd=None):
        """P(Y*>=k | x). With noise_sd (per input, original units) the input is a noisy
        reading and each mechanism is marginalised over Gaussian error using the
        logistic-normal approximation s_eff^2 = s^2 + 3 sd^2/pi^2."""
        X = np.atleast_2d(np.asarray(X, float))
        theta, s, _ = self.thresholds()
        if noise_sd is not None:
            s = np.sqrt(s ** 2 + 3.0 * np.asarray(noise_sd, float) ** 2 / np.pi ** 2)
        U = (X[:, :, None] - theta[None]) / s[None, :, None]
        F = np.exp(-np.logaddexp(0.0, np.clip(U, -500, 500)).sum(1))
        return 1.0 - F

    def predict_proba(self, X):
        """Control probabilities (lapse removed: it models labelling error, not demand)."""
        return tail_to_proba(self.tail_proba(X))

    def predict_proba_observed(self, X):
        """Distribution of a (noisy) observed label."""
        M, _ = noise_matrix(self.channel, self.thresholds()[2], self.K)
        return self.predict_proba(X) @ M.T

    def laplace_sd(self):
        """Posterior sd of the raw parameters (Laplace approximation)."""
        H = hessian(lambda p: self.nll(p, self._Z, self._y), self.params_)
        w, V = np.linalg.eigh(H)
        return np.sqrt(np.maximum(np.diag((V / np.maximum(w, 1e-8)) @ V.T), 0.0))

    # ---- persistence (plain JSON, no pickle) -------------------------------
    def to_dict(self):
        return {"K": self.K, "lapse": self.lapse, "shared_scale": self.shared_scale,
                "channel": self.channel,
                "center": self.center_.tolist(), "scale": self.scale_.tolist(),
                "params": self.params_.tolist()}

    @classmethod
    def from_dict(cls, d):
        m = cls(K=d["K"], lapse=d["lapse"], shared_scale=d["shared_scale"],
                channel=d.get("channel", "uniform"))
        m.center_, m.scale_ = np.array(d["center"]), np.array(d["scale"])
        m.params_ = np.array(d["params"])
        return m
