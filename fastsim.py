"""
Fast re-implementation of the RQ1 simulation (Fig. 5 - Fig. 8).

One file, one event loop, three SFCE policies with "Re-embed All"
(remap the new SFC f together with listAllSFC on every arrival).

------------------------------------------------------------------
STATE MODEL (Ready-state is made explicit here)
------------------------------------------------------------------
Physical devices
  * Edge device: always ON (it carries the cameras).  Power =
    base + CPU_used * weight + active cameras * camera power.
    There is NO cluster-level on/off: one function arriving never
    "turns on" a device or a cluster.
  * Cloud server: ON only while it hosts >= 1 ACTIVE CNF,
    otherwise OFF (consolidation, 0 W).

CNF container on an EDGE device ("Ready-state" assumption of [paper])
  * Every edge device keeps a pool of pre-created CNF containers in
    WARM state (image pulled, container created, RAM held, ~0 CPU).
  * Placing a CNF on an edge device   = WARM -> ACTIVE  (0 s, 0 J).
  * Removing a CNF from an edge device = ACTIVE -> WARM (0 s, 0 J).
  => moving CNFs to / between edge devices costs nothing.

CNF container on a CLOUD server
  * Placing a CNF on a server where it was not before
        = NULL -> WARM (cold start) -> ACTIVE
    cold start of a batch of x CNFs on one server (Table II of [6]):
        T_cs(x) = 4.24 + 0.70 x            [s]
        P_cs(x) = 112 + 0.455 x - 2.24e-3 x^2  [W]
  * Removing a CNF from a server = ACTIVE -> NULL (termination)
        T_t(x) = 36.91 + 0.35 x, P_t(x) = 1.12e-2 + 0.15 x

------------------------------------------------------------------
METRICS
------------------------------------------------------------------
Ideal power  = steady-state power of devices with ACTIVE CNFs only
               (reconfiguration assumed free, as in the literature).
Real power   = Ideal power + reconfiguration power, where
               reconfiguration energy of one batch = P(x) * T(x)
               for every cold-start and termination batch.
               Gap (Real - Ideal) = hidden reconfiguration cost.
               No min(P_max) clipping is applied to this gap.
Downtime     = for an existing SFC whose CNFs are cold-started by a
               re-embed: max over its cold-started CNFs of T_cs(x).
Fig. 8       = hourly downtime per SFC
             = sum of SFC downtimes in the hour / mean active SFCs.
Utilization  = mean active SFCs / 2100.

------------------------------------------------------------------
NETWORK
------------------------------------------------------------------
Edge access link (device <-> cluster gateway) 100 Mbps: checked per
device.  Cluster -> DC traffic goes over gateway uplink (10 Gbps)
and the Atlanta backbone (10 Gbps/link) to N1.  Since every such
flow has the same sink (N1) and flows are tiny w.r.t. 10 Gbps, the
routing is feasible iff for every subset S of clusters
    sum(demand of S) <= min-cut(S -> N1)
(single-sink max-flow / min-cut).  The 15 cut values are computed
once.  The N1 <-> DC border and the fat-tree are assumed
non-blocking.  EO is intra-cluster: offloaded CNFs only go to edge
devices of the same cluster, so EO traffic stays behind the gateway.
"""

import heapq
import itertools
import math

import networkx as nx

from config import (
    EDGE_CLUSTERS,
    DEVICES_PER_CLUSTER,
    CAMERAS_PER_DEVICE,
    EDGE_INGRESS,
    CLOUD_INGRESS,
    CLOUD_SERVERS,
    CORE_LINK_MBPS,
    EDGE_LINK_MBPS,
    MAX_SFC,
    CPU_EDGE,
    CPU_CLOUD,
    CNF_ORDER,
)
from topology import ATLANTA_LINKS
from cost_model import (
    EDGE_BASE_POWER_W,
    CLOUD_BASE_POWER_W,
    EDGE_POWER_WEIGHT_W_PER_PCT,
    CLOUD_POWER_WEIGHT_W_PER_PCT,
    EDGE_CAMERA_POWER_W,
)
from lifecycle_profile import cloud_cold_start, cloud_termination


EPS = 1e-9
N_EDGE = EDGE_CLUSTERS * DEVICES_PER_CLUSTER
SRV = 1000  # host id >= SRV means cloud server (SRV + index)

CPU_E = [CPU_EDGE[c] for c in CNF_ORDER]          # 3, 8, 13.6, 25
CPU_C = [CPU_CLOUD[c] for c in CNF_ORDER]         # -, 1.5, 6.5, 5
# Mbps on the hop after CNF k (Cap->Dec, Dec->Den, Den->LoS).
HOP_BW = [47.35, 16.32, 0.6]

POLICIES = ["Cloud", "Edge-cloud", "Edge-cloud + EO"]

# CPU each device keeps for every own SFC under EO (Cap + Dec).
EO_RESERVED_CPU = CPU_E[0] + CPU_E[1]


# ------------------------------------------------------------------
# Lifecycle cost tables (batch size x on one server)
# ------------------------------------------------------------------

_MAX_BATCH = 400
_CS_T = [0.0] + [cloud_cold_start(x, allow_extrapolation=True).duration_s
                 for x in range(1, _MAX_BATCH)]
_CS_E = [0.0] + [cloud_cold_start(x, allow_extrapolation=True).energy_j
                 for x in range(1, _MAX_BATCH)]
_TM_E = [0.0] + [cloud_termination(x, allow_extrapolation=True).energy_j
                 for x in range(1, _MAX_BATCH)]


def cold_start_time(x):
    return _CS_T[x] if x < _MAX_BATCH else 4.24 + 0.70 * x


def cold_start_energy(x):
    if x < _MAX_BATCH:
        return _CS_E[x]
    return cloud_cold_start(x, allow_extrapolation=True).energy_j


def termination_energy(x):
    if x < _MAX_BATCH:
        return _TM_E[x]
    return cloud_termination(x, allow_extrapolation=True).energy_j


# ------------------------------------------------------------------
# Edge-cloud prefix table (Algorithm 2, lines 4-7)
# ------------------------------------------------------------------

def _loop_prefixes(n):
    """
    n SFCs of one device, all CNFs at edge first; while the device is
    over capacity, offload the rightmost edge CNF of the SFC with the
    longest edge prefix (latest arrival first).
    Returns the edge prefix length (1..4) per SFC, in arrival order.
    """
    cum = [sum(CPU_E[:p]) for p in range(5)]
    p = [4] * n
    while sum(cum[x] for x in p) > 100.0 + EPS:
        i = max((i for i in range(n) if p[i] > 1),
                key=lambda i: (p[i], i))
        p[i] -= 1
    return p


PREFIX_TABLE = [_loop_prefixes(n) for n in range(CAMERAS_PER_DEVICE + 1)]


# ------------------------------------------------------------------
# Backbone min-cut table
# ------------------------------------------------------------------

def _cluster_cuts():
    g = nx.DiGraph()
    for u, v in ATLANTA_LINKS:
        g.add_edge(u, v, capacity=CORE_LINK_MBPS)
        g.add_edge(v, u, capacity=CORE_LINK_MBPS)
    for c, ingress in enumerate(EDGE_INGRESS):
        g.add_edge(f"gw{c}", ingress, capacity=CORE_LINK_MBPS)

    cuts = {}
    for mask in range(1, 1 << EDGE_CLUSTERS):
        h = g.copy()
        for c in range(EDGE_CLUSTERS):
            if mask >> c & 1:
                h.add_edge("SRC", f"gw{c}")  # infinite capacity
        cuts[mask] = nx.maximum_flow_value(h, "SRC", CLOUD_INGRESS)
    return cuts


CLUSTER_CUTS = _cluster_cuts()
_CUT_LIST = sorted(CLUSTER_CUTS.items())


def backbone_feasible(demand):
    for mask, cap in _CUT_LIST:
        total = 0.0
        for c in range(EDGE_CLUSTERS):
            if mask >> c & 1:
                total += demand[c]
        if total > cap + EPS:
            return False
    return True


# ------------------------------------------------------------------
# Simulation
# ------------------------------------------------------------------

class SFC:
    __slots__ = ("rid", "dev", "cluster", "arrival", "departure",
                 "hosts", "alive")

    def __init__(self, request):
        self.rid = request.request_id
        c, i = (int(x) for x in request.source_device.split("_")[1:])
        self.dev = c * DEVICES_PER_CLUSTER + i
        self.cluster = c
        self.arrival = request.arrival_time
        self.departure = request.departure_time
        self.hosts = None   # tuple of 4 host ids
        self.alive = True


class FastSimulation:
    def __init__(self, policy, n_servers=CLOUD_SERVERS):
        if policy not in POLICIES:
            raise ValueError(policy)
        self.policy = policy
        self.eo = policy == "Edge-cloud + EO"
        self.n_servers = n_servers

        self.active = []                 # SFC objects, arrival order
        self.dev_count = [0] * N_EDGE    # active SFCs per device
        self.edge_cpu = [0.0] * N_EDGE
        self.srv_cpu = [0.0] * n_servers

    # ---------------- embedding (one Re-embed All pass) -------------

    def reembed(self, order):
        """
        Map all SFCs of `order` (arrival order) from scratch.
        Returns (hosts per SFC, edge_cpu, srv_cpu) or None if the
        whole set cannot be embedded.
        """
        eo = self.eo
        cloud_only = self.policy == "Cloud"
        ns = self.n_servers

        srv_free = [100.0] * ns
        srv_ptr = {}                     # first-fit pointer per size
        link = [0.0] * N_EDGE
        demand = [0.0] * EDGE_CLUSTERS
        edge_cpu = [0.0] * N_EDGE
        rank = [0] * N_EDGE
        dev_count = self.dev_count

        if eo:
            # Cap + Dec of every own SFC are reserved on its source
            # device: Cap must stay there, and keeping Dec local means
            # an own SFC never has to send raw video (47 Mbps) out.
            # Den / LoS capacity is shared first-come-first-served
            # (arrival order) between own SFCs and CNFs offloaded by
            # neighbours of the same cluster -> EO can take resources
            # that later own SFCs would have used.
            cpu_free = [100.0 - EO_RESERVED_CPU * n for n in dev_count]
            eo_ptr = {}

        result = []

        for sfc in order:
            d = sfc.dev
            if cloud_only:
                p = 1
            else:
                p = PREFIX_TABLE[dev_count[d]][rank[d]]
                rank[d] += 1

            hosts = [d, d, d, d]
            edge_cpu[d] += CPU_E[0]

            # --- local edge prefix ---
            k = 1
            if eo:
                edge_cpu[d] += CPU_E[1]      # reserved Dec
                k = 2
                while k < p and cpu_free[d] + EPS >= CPU_E[k]:
                    cpu_free[d] -= CPU_E[k]
                    edge_cpu[d] += CPU_E[k]
                    k += 1
            else:
                while k < p:
                    edge_cpu[d] += CPU_E[k]
                    k += 1

            # --- offloaded suffix: EO (intra-cluster) then cloud ---
            in_cloud = False
            while k < 4:
                need = CPU_E[k]
                host = -1

                if eo and not in_cloud:
                    prev = hosts[k - 1]
                    bw_in = HOP_BW[k - 1]
                    # keep the chain together on the previous host
                    if (prev != d and cpu_free[prev] + EPS >= need):
                        host = prev
                    else:
                        base = sfc.cluster * DEVICES_PER_CLUSTER
                        key = (sfc.cluster, k)
                        j = eo_ptr.get(key, 0)
                        while (j < DEVICES_PER_CLUSTER
                               and cpu_free[base + j] + EPS < need):
                            j += 1
                        eo_ptr[key] = j
                        prev_link_ok = (
                            link[prev] + bw_in <= EDGE_LINK_MBPS + EPS
                        )
                        if prev_link_ok:
                            while j < DEVICES_PER_CLUSTER:
                                h = base + j
                                if (h != d and h != prev
                                        and cpu_free[h] + EPS >= need
                                        and link[h] + bw_in
                                        <= EDGE_LINK_MBPS + EPS):
                                    host = h
                                    break
                                j += 1
                    if host >= 0:
                        cpu_free[host] -= need
                        edge_cpu[host] += need
                        hosts[k] = host
                        if host != prev:
                            link[prev] += bw_in
                            link[host] += bw_in
                        k += 1
                        continue

                # cloud: first-fit over servers
                in_cloud = True
                need = CPU_C[k]
                j = srv_ptr.get(need, 0)
                while j < ns and srv_free[j] + EPS < need:
                    j += 1
                if j >= ns:
                    return None
                srv_ptr[need] = j
                # true first-fit: pointer only skips full servers
                srv_free[j] -= need
                hosts[k] = SRV + j

                prev = hosts[k - 1]
                if prev < SRV:           # edge -> cloud hop
                    bw = HOP_BW[k - 1]
                    link[prev] += bw
                    demand[prev // DEVICES_PER_CLUSTER] += bw
                k += 1

            result.append(tuple(hosts))

        for value in link:
            if value > EDGE_LINK_MBPS + EPS:
                return None
        if not backbone_feasible(demand):
            return None

        srv_cpu = [100.0 - f for f in srv_free]
        return result, edge_cpu, srv_cpu

    # ---------------- power ----------------

    def ideal_power_w(self):
        edge = (N_EDGE * EDGE_BASE_POWER_W
                + EDGE_POWER_WEIGHT_W_PER_PCT * sum(self.edge_cpu)
                + EDGE_CAMERA_POWER_W * len(self.active))
        cloud = 0.0
        for cpu in self.srv_cpu:
            if cpu > EPS:
                cloud += CLOUD_BASE_POWER_W + CLOUD_POWER_WEIGHT_W_PER_PCT * cpu
        return edge + cloud

    # ---------------- event loop ----------------

    def run(self, requests, hours):
        horizon = hours * 3600.0
        rec = [dict(arrived=0, accepted=0, ideal_j=0.0, reconfig_j=0.0,
                    sfc_seconds=0.0, downtime_s=0.0, disrupted_sfcs=0,
                    cold_starts=0, terminations=0, cloud_cnfs_s=0.0,
                    active_servers_s=0.0)
               for _ in range(hours)]

        departures = []   # heap (time, seq, sfc)
        seq = itertools.count()
        now = 0.0
        power = self.ideal_power_w()
        n_cloud = 0
        n_on = 0

        def advance(t):
            nonlocal now
            t = min(t, horizon)
            while now < t:
                h = int(now // 3600)
                end = min(t, (h + 1) * 3600.0)
                dt = end - now
                r = rec[h]
                r["ideal_j"] += power * dt
                r["sfc_seconds"] += len(self.active) * dt
                r["cloud_cnfs_s"] += n_cloud * dt
                r["active_servers_s"] += n_on * dt
                now = end

        def refresh():
            nonlocal power, n_cloud, n_on
            power = self.ideal_power_w()
            n_cloud = sum(1 for s in self.active for x in s.hosts[1:]
                          if x >= SRV)
            n_on = sum(1 for c in self.srv_cpu if c > EPS)

        def depart_until(t):
            while departures and departures[0][0] <= t:
                td, _, sfc = heapq.heappop(departures)
                advance(td)
                self.active.remove(sfc)
                sfc.alive = False
                self.dev_count[sfc.dev] -= 1
                term = {}
                for k in range(4):
                    host = sfc.hosts[k]
                    if host >= SRV:
                        self.srv_cpu[host - SRV] -= CPU_C[k]
                        if self.srv_cpu[host - SRV] < EPS:
                            self.srv_cpu[host - SRV] = 0.0
                        term[host] = term.get(host, 0) + 1
                    else:
                        self.edge_cpu[host] -= CPU_E[k]
                if td < horizon:
                    r = rec[int(td // 3600)]
                    for x in term.values():
                        r["reconfig_j"] += termination_energy(x)
                        r["terminations"] += x
                refresh()

        for request in requests:
            t = request.arrival_time
            if t >= horizon:
                break
            depart_until(t)
            advance(t)

            h = int(t // 3600)
            r = rec[h]
            r["arrived"] += 1

            sfc = SFC(request)
            self.active.append(sfc)
            self.dev_count[sfc.dev] += 1

            if self.dev_count[sfc.dev] > CAMERAS_PER_DEVICE:
                raise RuntimeError("more SFCs than cameras on a device")

            out = self.reembed(self.active)
            if out is None:
                self.active.pop()
                self.dev_count[sfc.dev] -= 1
                continue

            new_hosts, self.edge_cpu, self.srv_cpu = out
            r["accepted"] += 1

            # ---- reconfiguration diff for existing SFCs ----
            cold = {}
            term = {}
            moved = []
            for s, hosts in zip(self.active, new_hosts):
                old = s.hosts
                if old is not None and old != hosts:
                    started = []
                    for k in range(1, 4):
                        if hosts[k] != old[k]:
                            if hosts[k] >= SRV:
                                cold[hosts[k]] = cold.get(hosts[k], 0) + 1
                                started.append(hosts[k])
                            if old[k] >= SRV:
                                term[old[k]] = term.get(old[k], 0) + 1
                    if started:
                        moved.append(started)
                elif old is None:
                    # first deployment of the new SFC: counted as a
                    # cold start (energy) but not as downtime.
                    for k in range(1, 4):
                        if hosts[k] >= SRV:
                            cold[hosts[k]] = cold.get(hosts[k], 0) + 1
                s.hosts = hosts

            for started in moved:
                r["downtime_s"] += max(cold_start_time(cold[x])
                                       for x in started)
                r["disrupted_sfcs"] += 1
            for x in cold.values():
                r["reconfig_j"] += cold_start_energy(x)
                r["cold_starts"] += x
            for x in term.values():
                r["reconfig_j"] += termination_energy(x)
                r["terminations"] += x

            heapq.heappush(departures, (sfc.departure, next(seq), sfc))
            refresh()

        depart_until(horizon)
        advance(horizon)

        rows = []
        for h, r in enumerate(rec):
            mean_active = r["sfc_seconds"] / 3600.0
            ideal_kw = r["ideal_j"] / 3600.0 / 1000.0
            reconf_kw = r["reconfig_j"] / 3600.0 / 1000.0
            rows.append({
                "strategy": self.policy,
                "hour": h + 1,
                "arrived": r["arrived"],
                "accepted": r["accepted"],
                "acceptance_ratio": (r["accepted"] / r["arrived"]
                                     if r["arrived"] else float("nan")),
                "mean_active_sfcs": mean_active,
                "utilization": mean_active / MAX_SFC,
                "ideal_power_kw": ideal_kw,
                "reconfig_power_kw": reconf_kw,
                "real_power_kw": ideal_kw + reconf_kw,
                "mean_cloud_cnfs": r["cloud_cnfs_s"] / 3600.0,
                "mean_active_servers": r["active_servers_s"] / 3600.0,
                "cold_starts": r["cold_starts"],
                "terminations": r["terminations"],
                "disrupted_sfcs": r["disrupted_sfcs"],
                "downtime_total_s": r["downtime_s"],
                "downtime_per_sfc_s": (r["downtime_s"] / mean_active
                                       if mean_active > 0 else 0.0),
            })
        return rows


if __name__ == "__main__":
    import time
    from workload import generate_requests
    from topology import build_topology
    from config import ARRIVALS_PER_HOUR

    _, _, _, cameras = build_topology()
    reqs = generate_requests(cameras, ARRIVALS_PER_HOUR, seed=0)
    print("prefix table:", PREFIX_TABLE)
    print("cluster cuts (Mbps):", CLUSTER_CUTS)
    for policy in POLICIES:
        t0 = time.time()
        rows = FastSimulation(policy).run(reqs, len(ARRIVALS_PER_HOUR))
        print(f"\n{policy}: {time.time() - t0:.1f} s")
        for row in rows:
            print(f"  h{row['hour']:2d} acc={row['acceptance_ratio']:.2f}"
                  f" u={row['utilization']:.2f}"
                  f" I={row['ideal_power_kw']:5.1f}"
                  f" R={row['real_power_kw']:5.1f}"
                  f" D/SFC={row['downtime_per_sfc_s']:7.1f}"
                  f" cloudCNF={row['mean_cloud_cnfs']:6.0f}")
