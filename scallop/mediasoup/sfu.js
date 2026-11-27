// mediasoup as the software SFU of the Scallop comparison, fed plain RTP so
// that TRex can drive it like the XDP data plane:
//
//   SFU_LISTEN=192.168.101.1 SFU_PORT=3000 SFU_RECEIVERS="ip:port ip:port ..." node sfu.js
//
// One worker (one core: pin it with taskset), one router, one PlainTransport
// for the producer on SFU_LISTEN:SFU_PORT (comedia: it answers whoever sends),
// and one PlainTransport + consumer per receiver, connected to that receiver's
// address. The stream is the bench's: AV1, payload type 45, SSRC 0x11223344,
// the dependency descriptor in a one-byte extension with id 12 (scallop's
// model default). Prints "MEDIASOUP READY" once every consumer exists, and the
// packets each consumer has sent on SIGUSR2 and at exit.
//
// SFU_MEETINGS=<file.json> instead of SFU_RECEIVERS: many meetings at once
// (repbench/meetbench.py). {"producers": [ssrc, ...], "participants": [{"addr":
// "ip:port", "consume": [ssrc, ...]}, ...]}: every producer on the one comedia
// transport (one client sends them all, told apart by SSRC), and per participant
// one transport to its address carrying a consumer for each stream it receives
// -- the others of its meeting -- as a WebRTC participant bundles its streams.
"use strict";
const mediasoup = require("mediasoup");

const LISTEN = process.env.SFU_LISTEN || "127.0.0.1";
const PORT = parseInt(process.env.SFU_PORT || "3000", 10);
const RECEIVERS = (process.env.SFU_RECEIVERS || "").split(/\s+/).filter(Boolean);
const SSRC = parseInt(process.env.SFU_SSRC || "0x11223344", 16);
const DD_URI = "https://aomediacodec.github.io/av1-rtp-spec/#dependency-descriptor-rtp-header-extension";

async function main() {
  const worker = await mediasoup.createWorker({ logLevel: "warn" });
  worker.on("died", () => { console.error("worker died"); process.exit(1); });
  const router = await worker.createRouter({
    mediaCodecs: [{ kind: "video", mimeType: "video/AV1", clockRate: 90000 }],
  });
  const ptx = await router.createPlainTransport({
    listenInfo: { protocol: "udp", ip: LISTEN, port: PORT }, rtcpMux: true, comedia: true,
  });
  const produce = (ssrc) => ptx.produce({
    kind: "video",
    rtpParameters: {
      codecs: [{ mimeType: "video/AV1", payloadType: 45, clockRate: 90000 }],
      headerExtensions: [{ uri: DD_URI, id: 12 }],
      encodings: [{ ssrc }],
    },
  });
  const consumers = [];
  if (process.env.SFU_MEETINGS) {
    const m = JSON.parse(require("fs").readFileSync(process.env.SFU_MEETINGS, "utf8"));
    const bySsrc = new Map();
    for (const ssrc of m.producers) bySsrc.set(ssrc, await produce(ssrc));
    for (const part of m.participants) {
      const [ip, port] = part.addr.split(":");
      const t = await router.createPlainTransport({
        listenInfo: { protocol: "udp", ip: LISTEN }, rtcpMux: true, comedia: false,
      });
      await t.connect({ ip, port: parseInt(port, 10) });
      for (const ssrc of part.consume) {
        const c = await t.consume({ producerId: bySsrc.get(ssrc).id,
                                    rtpCapabilities: router.rtpCapabilities });
        consumers.push({ r: part.addr, c });
      }
    }
    const producers = [...bySsrc.values()];
    process.on("SIGUSR2", async () => {
      let rx = 0, tx = 0;
      for (const p of producers) rx += ((await p.getStats())[0] || {}).packetCount || 0;
      for (const { c } of consumers) {
        tx += ((await c.getStats()).find((x) => x.type === "outbound-rtp") || {}).packetCount || 0;
      }
      console.log(`STATS producers ${producers.length} packets ${rx}, consumers ${consumers.length} sent ${tx}`);
    });
    const stop = () => { worker.close(); process.exit(0); };
    process.on("SIGINT", stop);
    process.on("SIGTERM", stop);
    console.log(`MEDIASOUP READY ${LISTEN}:${PORT} -> ${producers.length} producers, ` +
                `${m.participants.length} participants, ${consumers.length} consumers, worker pid ${worker.pid}`);
    console.log("BPF program attached (no BPF here: the line repbench's launch_program waits for)");
    return;
  }
  const producer = await produce(SSRC);
  for (const r of RECEIVERS) {
    const [ip, port] = r.split(":");
    const t = await router.createPlainTransport({
      listenInfo: { protocol: "udp", ip: LISTEN }, rtcpMux: true, comedia: false,
    });
    await t.connect({ ip, port: parseInt(port, 10) });
    const c = await t.consume({ producerId: producer.id, rtpCapabilities: router.rtpCapabilities });
    consumers.push({ r, c });
  }
  const report = async (tag) => {
    if (worker.closed) { console.log(`${tag} worker already closed`); return; }
    const p = (await producer.getStats())[0] || {};
    let sent = 0;
    for (const { c } of consumers) {
      const s = (await c.getStats()).find((x) => x.type === "outbound-rtp") || {};
      sent += s.packetCount || 0;
    }
    console.log(`${tag} producer packets ${p.packetCount || 0}, consumers sent ${sent} ` +
      `(${consumers.length} consumers), ext ${JSON.stringify(consumers.length ? consumers[0].c.rtpParameters.headerExtensions.map((h) => h.uri.split("/").pop()) : [])}`);
  };
  process.on("SIGUSR2", () => report("STATS"));
  const stop = async () => {
    try { await report("FINAL"); } catch (e) { console.log(`FINAL stats unavailable: ${e.message}`); }
    worker.close();
    process.exit(0);
  };
  // Stats once a second from inside, so that the last line before a signal is
  // a recent one even if the worker goes first.
  if (process.env.SFU_STATS_EVERY) setInterval(() => report("STATS").catch(() => {}),
                                                parseInt(process.env.SFU_STATS_EVERY, 10));
  process.on("SIGINT", stop);
  process.on("SIGTERM", stop);
  console.log(`MEDIASOUP READY ${LISTEN}:${PORT} -> ${RECEIVERS.length} receivers, worker pid ${worker.pid}`);
  console.log("BPF program attached (no BPF here: the line repbench's launch_program waits for)");
}

main().catch((e) => { console.error(e); process.exit(1); });
