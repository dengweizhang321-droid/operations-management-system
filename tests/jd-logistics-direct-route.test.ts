import assert from "node:assert/strict";
import { connect, createServer, type Socket } from "node:net";
import test from "node:test";
import { isJdLogisticsDirectHost, physicalIpv4Address, startJdLogisticsDirectRoute } from "../lib/jd/logistics-direct-route";

const ipv4 = (address: string) => ({ address, netmask: "255.255.255.0", family: "IPv4" as const, mac: "", internal: false, cidr: null });

test("only the two logistics domains use the direct route", () => {
  for (const host of ["wl.jdl.com", "jdl.com", "s3-ipv6.cn-north-1.jdcloud-oss.com"]) assert.equal(isJdLogisticsDirectHost(host), true, host);
  for (const host of ["shop.jd.com", "evil-jdl.com", "jdl.com.evil.invalid", "jdl.com\r\nx"]) assert.equal(isJdLogisticsDirectHost(host), false, host);
});

test("a tunnel address is never taken for the physical network", async () => {
  assert.equal(physicalIpv4Address({ utun4: [ipv4("198.18.0.1")], en0: [ipv4("192.168.1.5")] }), "192.168.1.5");
  assert.equal(await startJdLogisticsDirectRoute({ platform: "darwin", interfaces: { utun4: [ipv4("198.18.0.1")] } }), null);
  assert.equal(await startJdLogisticsDirectRoute({ platform: "win32" }), null);
});

test("the forwarder falls back to the system route and refuses other hosts", async () => {
  const echo = createServer(socket => { socket.pipe(socket); });
  await new Promise<void>(resolve => echo.listen(0, "127.0.0.1", resolve));
  const echoPort = (echo.address() as { port: number }).port;
  const used: string[] = [];
  const route = await startJdLogisticsDirectRoute({ platform: "darwin", interfaces: { en0: [ipv4("127.0.0.1")] },
    direct: async () => { used.push("direct"); throw new Error("unreachable"); },
    fallback: async host => { used.push(`fallback:${host}`); return new Promise<Socket>(resolve => { const socket = connect(echoPort, "127.0.0.1", () => resolve(socket)); }); } });
  assert.ok(route);
  const talk = (target: string, payload: string) => new Promise<string>(resolve => {
    let seen = ""; const socket = connect(Number(new URL(route.proxyServer).port), "127.0.0.1", () => socket.write(`CONNECT ${target} HTTP/1.1\r\n\r\n`));
    socket.on("data", chunk => { const first = !seen; seen += chunk.toString(); if (first && payload && seen.includes(" 200 ")) socket.write(payload); if (payload && seen.endsWith(payload)) socket.destroy(); });
    socket.on("close", () => resolve(seen));
  });
  try {
    assert.match(await talk("wl.jdl.com:443", "hello"), /200 Connection Established\r\n\r\nhello$/);
    assert.match(await talk("shop.jd.com:443", ""), /^HTTP\/1\.1 403/);
    assert.match(await talk("wl.jdl.com:80", ""), /^HTTP\/1\.1 403/);
    assert.deepEqual(used, ["direct", "fallback:wl.jdl.com"]);
  } finally { await route.close(); await new Promise(resolve => echo.close(resolve)); }
});
