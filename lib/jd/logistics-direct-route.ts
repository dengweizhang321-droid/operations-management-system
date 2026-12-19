import { Resolver } from "node:dns/promises";
import { connect, createServer, type Socket } from "node:net";
import { networkInterfaces, type NetworkInterfaceInfo } from "node:os";

/** A system-wide VPN/proxy on this Mac can send JD Logistics hosts through a
 * slow node (2026-12-19: 6-8 s per TLS handshake against 0.1 s directly), which
 * made every hourly retry fail. This route only carries the logistics browser's
 * own traffic to these two domains over the physical network interface. Every
 * other host, and every other program, keeps the system route. */
const directDomains = ["jdl.com", "jdcloud-oss.com"] as const;
const dnsServers = ["223.5.5.5", "119.29.29.29"];
const connectTimeoutMs = 10_000;

export function isJdLogisticsDirectHost(host: string) {
  const name = host.toLowerCase();
  return /^[a-z0-9.-]+$/.test(name) && directDomains.some(domain => name === domain || name.endsWith(`.${domain}`));
}

/** IPv4 address of a physical macOS interface; tunnels (utun) never qualify. */
export function physicalIpv4Address(interfaces: NodeJS.Dict<NetworkInterfaceInfo[]>) {
  for (const name of Object.keys(interfaces).filter(item => /^en\d+$/.test(item)).sort((a, b) => Number(a.slice(2)) - Number(b.slice(2)))) {
    const found = interfaces[name]?.find(item => item.family === "IPv4" && !item.internal && !item.address.startsWith("169.254."));
    if (found) return found.address;
  }
  return null;
}

export function jdLogisticsDirectPacUrl(port: number) {
  const tests = directDomains.map(domain => `h=="${domain}"||dnsDomainIs(h,".${domain}")`).join("||");
  return `data:application/x-ns-proxy-autoconfig,${encodeURIComponent(
    `function FindProxyForURL(u,h){return u.substring(0,6)=="https:"&&(${tests})?"PROXY 127.0.0.1:${port}; DIRECT":"DIRECT"}`)}`;
}

function open(options: { host: string; port: number; localAddress?: string }) {
  return new Promise<Socket>((resolve, reject) => {
    const socket = connect(options);
    const failed = (error: Error) => { clearTimeout(timer); socket.destroy(); reject(error); };
    const timer = setTimeout(() => failed(new Error("JD_LOGISTICS_DIRECT_CONNECT_TIMEOUT")), connectTimeoutMs);
    socket.once("error", failed);
    socket.once("connect", () => { clearTimeout(timer); socket.off("error", failed); resolve(socket); });
  });
}

async function openDirect(host: string, port: number, localAddress: string) {
  const resolver = new Resolver({ timeout: 2_000, tries: 1 });
  resolver.setServers(dnsServers); resolver.setLocalAddress(localAddress);
  const addresses = await resolver.resolve4(host);
  return open({ host: addresses[0], port, localAddress });
}

export type JdLogisticsDirectRoute = { proxyServer: string; pacUrl: string; close: () => Promise<void> };

/** Starts a loopback CONNECT forwarder. Returns null where it does not apply, so
 * the caller keeps the system route. If the direct path fails for one
 * connection, that connection falls back to the system route. TLS stays end to
 * end between the browser and JD; the forwarder only sees encrypted bytes. */
export async function startJdLogisticsDirectRoute(dependencies: {
  platform?: NodeJS.Platform; interfaces?: NodeJS.Dict<NetworkInterfaceInfo[]>;
  direct?: (host: string, port: number, localAddress: string) => Promise<Socket>;
  fallback?: (host: string, port: number) => Promise<Socket>;
} = {}): Promise<JdLogisticsDirectRoute | null> {
  if ((dependencies.platform ?? process.platform) !== "darwin") return null;
  const localAddress = physicalIpv4Address(dependencies.interfaces ?? networkInterfaces());
  if (!localAddress) return null;
  const direct = dependencies.direct ?? openDirect;
  const fallback = dependencies.fallback ?? ((host: string, port: number) => open({ host, port }));
  const sockets = new Set<Socket>();
  const track = (socket: Socket) => {
    sockets.add(socket); socket.on("error", () => socket.destroy()); socket.once("close", () => sockets.delete(socket));
  };
  const server = createServer(client => {
    track(client);
    let head = "";
    const read = (chunk: Buffer) => {
      head += chunk.toString("latin1");
      if (!head.includes("\r\n\r\n")) { if (head.length > 8_192) client.destroy(); return; }
      client.off("data", read); client.pause();
      const host = /^CONNECT ([A-Za-z0-9.-]+):443 HTTP\/1\.[01]\r\n/.exec(head)?.[1];
      if (!host || !isJdLogisticsDirectHost(host)) { client.end("HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n"); return; }
      void (async () => {
        const upstream = await direct(host, 443, localAddress).catch(() => fallback(host, 443));
        track(upstream);
        if (client.destroyed) { upstream.destroy(); return; }
        client.once("close", () => upstream.destroy()); upstream.once("close", () => client.destroy());
        client.write("HTTP/1.1 200 Connection Established\r\n\r\n");
        client.pipe(upstream); upstream.pipe(client);
      })().catch(() => { client.end("HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n"); });
    };
    client.on("data", read);
  });
  const port = await new Promise<number | null>(resolve => {
    server.once("error", () => resolve(null));
    server.listen(0, "127.0.0.1", () => { const address = server.address(); resolve(address && typeof address === "object" ? address.port : null); });
  });
  if (!port) return null;
  return { proxyServer: `http://127.0.0.1:${port}`, pacUrl: jdLogisticsDirectPacUrl(port), close: () => new Promise<void>(resolve => {
    server.close(() => resolve()); for (const socket of sockets) socket.destroy();
  }) };
}
