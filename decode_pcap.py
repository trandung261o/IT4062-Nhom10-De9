#!/usr/bin/env python3
"""
decode_pcap.py - Đọc file pcap do tcpdump ghi, ghép lại luồng TCP của từng kết
nối tới server và tách thành các khung EXAM/1 (LEN 4 byte + TYPE 1 byte +
payload). Dùng làm bằng chứng đóng khung đúng trên TCP.

    sudo tcpdump -i lo -s 0 -B 16384 -w bc2_tcpdump_phien.pcap 'tcp port 5600'
    python3 decode_pcap.py bc2_tcpdump_phien.pcap --port 5600 > bc2_khung_phien.txt
    python3 decode_pcap.py bc2_tcpdump_tai.pcap --port 5600 --summary > bc2_khung_tai.txt

Chỉ dùng thư viện chuẩn. Hỗ trợ pcap (không phải pcapng), IPv4, linktype
Ethernet (tcpdump -i lo), Linux cooked (-i any), RAW.
"""
import argparse
import bisect
import collections
import struct
import sys

MAX_PAYLOAD = 65536
HEADER = 5
TYPE_NAMES = {
    0x01: "HELLO", 0x02: "LIST", 0x03: "CREATE", 0x04: "JOIN", 0x05: "START",
    0x06: "ANSWER", 0x07: "SUBMIT", 0x08: "TIME", 0x09: "QUIT", 0x0A: "RESUME",
    0x81: "OK", 0x82: "ERR", 0x83: "ROOMS", 0x84: "PAPER", 0x85: "EVENT",
    0x86: "ANS_ACK", 0x87: "RESULT", 0x88: "TIME_LEFT", 0x89: "ANSWERS",
}
LINK_ETHERNET, LINK_RAW, LINK_RAW2, LINK_SLL, LINK_SLL2, LINK_NULL = 1, 101, 12, 113, 276, 0
TCP_FIN, TCP_SYN, TCP_RST = 0x01, 0x02, 0x04


def read_pcap(path):
    """Sinh (thời điểm, linktype, bytes gói) từ file pcap."""
    with open(path, "rb") as f:
        head = f.read(24)
        if len(head) < 24:
            raise SystemExit("file pcap rỗng hoặc hỏng")
        magic = struct.unpack("<I", head[:4])[0]
        if magic in (0xA1B2C3D4, 0xA1B23C4D):
            endian = "<"
        elif magic in (0xD4C3B2A1, 0x4D3CB2A1):
            endian = ">"
        else:
            raise SystemExit("không phải pcap cổ điển (pcapng?): dùng tcpdump -w, không dùng Wireshark lưu .pcapng")
        nano = magic in (0xA1B23C4D, 0x4D3CB2A1)
        linktype = struct.unpack(endian + "I", head[20:24])[0]
        while True:
            rec = f.read(16)
            if len(rec) < 16:
                return
            sec, frac, incl, _orig = struct.unpack(endian + "IIII", rec)
            data = f.read(incl)
            yield sec + frac / (1e9 if nano else 1e6), linktype, data


def ip_payload(linktype, data):
    """Bỏ lớp liên kết, trả gói IPv4 hoặc None."""
    if linktype == LINK_ETHERNET:
        if len(data) < 14:
            return None
        eth_type = struct.unpack("!H", data[12:14])[0]
        off = 14
        if eth_type == 0x8100:                       # VLAN
            eth_type = struct.unpack("!H", data[16:18])[0]
            off = 18
        return data[off:] if eth_type == 0x0800 else None
    if linktype == LINK_SLL:
        return data[16:] if struct.unpack("!H", data[14:16])[0] == 0x0800 else None
    if linktype == LINK_SLL2:
        return data[20:] if struct.unpack("!H", data[0:2])[0] == 0x0800 else None
    if linktype in (LINK_RAW, LINK_RAW2):
        return data
    if linktype == LINK_NULL:
        return data[4:]
    return None


class Direction:
    def __init__(self):
        self.base = None            # số thứ tự của byte dữ liệu đầu tiên
        self.segments = []          # (offset, bytes, thời điểm)
        self.fin = False
        self.rst = False

    def assemble(self):
        """Ghép theo offset, bỏ phần truyền lại.
        Trả (bytes, số byte thiếu, danh sách (offset bắt đầu, thời điểm) mỗi segment)."""
        out = bytearray()
        starts = []
        missing = 0
        for off, data, ts in sorted(self.segments, key=lambda s: s[0]):
            if off + len(data) <= len(out):
                continue                        # trùng hoàn toàn (truyền lại)
            if off > len(out):
                missing += off - len(out)       # lỗ: tcpdump bỏ gói
                out.extend(b"\x00" * (off - len(out)))
            start = len(out)
            out.extend(data[start - off:])
            starts.append((start, ts))
        return bytes(out), missing, starts


class Connection:
    def __init__(self, cid, client):
        self.cid = cid
        self.client = client
        self.syn_ts = None
        self.c2s = Direction()
        self.s2c = Direction()


def parse_packets(path, port):
    conns = collections.OrderedDict()
    for ts, linktype, data in read_pcap(path):
        ip = ip_payload(linktype, data)
        if ip is None or len(ip) < 20 or ip[0] >> 4 != 4 or ip[9] != 6:
            continue
        ihl = (ip[0] & 0x0F) * 4
        total = struct.unpack("!H", ip[2:4])[0]
        src = ".".join(map(str, ip[12:16]))
        dst = ".".join(map(str, ip[16:20]))
        tcp = ip[ihl:total]
        if len(tcp) < 20:
            continue
        sport, dport, seq = struct.unpack("!HHI", tcp[:8])
        thl = (tcp[12] >> 4) * 4
        flags = tcp[13]
        payload = tcp[thl:]
        if dport == port:
            key, direction = (src, sport), "c2s"
        elif sport == port:
            key, direction = (dst, dport), "s2c"
        else:
            continue
        if key not in conns or (flags & TCP_SYN and not flags & 0x10 and conns[key].c2s.fin):
            conns[key] = Connection(len(conns) + 1, key)   # cổng nguồn được dùng lại
        conn = conns[key]
        d = conn.c2s if direction == "c2s" else conn.s2c
        if flags & TCP_SYN:
            d.base = (seq + 1) & 0xFFFFFFFF
            if direction == "c2s" and conn.syn_ts is None:
                conn.syn_ts = ts
        if payload:
            if d.base is None:
                d.base = seq                           # bắt gói giữa chừng kết nối
            off = (seq - d.base) & 0xFFFFFFFF
            d.segments.append((off, payload, ts))
        if flags & TCP_FIN:
            d.fin = True
        if flags & TCP_RST:
            d.rst = True
    return list(conns.values())


def split_frames(stream, starts):
    """Tách luồng byte thành khung giống recv_msg của server.
    Trả (danh sách khung, phần dở cuối luồng, thông báo lỗi LEN hoặc None)."""
    offsets = [s for s, _ in starts]
    frames = []
    pos = 0
    while len(stream) - pos >= HEADER:
        length, mtype = struct.unpack("!IB", stream[pos:pos + HEADER])
        if length > MAX_PAYLOAD:
            return frames, stream[pos:], f"LEN={length} > MAX_PAYLOAD tại byte {pos}"
        end = pos + HEADER + length
        if end > len(stream):
            break                               # khung dở
        first = bisect.bisect_right(offsets, pos) - 1       # segment chứa byte đầu
        last = bisect.bisect_right(offsets, end - 1) - 1    # segment chứa byte cuối
        frames.append({"pos": pos, "len": length, "type": mtype, "seg": first,
                       "payload": stream[pos + HEADER:end], "ts": starts[first][1],
                       "segments": last - first + 1, "header": stream[pos:pos + HEADER]})
        pos = end
    return frames, stream[pos:], None


def show_payload(p, limit):
    text = p.decode("utf-8", "replace").replace("\n", "\\n")
    return text if len(text) <= limit else text[:limit] + "..."


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pcap")
    ap.add_argument("--port", type=int, default=5600)
    ap.add_argument("--summary", action="store_true", help="chỉ in tổng kết (cho file bắt lúc chạy tải)")
    ap.add_argument("--width", type=int, default=60, help="số ký tự payload in ra")
    args = ap.parse_args()

    conns = parse_packets(args.pcap, args.port)
    if not conns:
        raise SystemExit(f"không có kết nối nào tới cổng {args.port}")
    first_ts = [c.syn_ts for c in conns if c.syn_ts is not None]
    first_ts += [seg[2] for c in conns for d in (c.c2s, c.s2c) for seg in d.segments[:1]]
    t0 = min(first_ts) if first_ts else 0

    stat = collections.Counter()
    type_count = collections.Counter()
    notes = collections.defaultdict(list)
    for conn in conns:
        stat["conns"] += 1
        stat["syn"] += conn.syn_ts is not None
        how = []
        if conn.c2s.rst or conn.s2c.rst:
            how.append("RST " + ("client" if conn.c2s.rst else "server"))
            stat["rst"] += 1
        elif conn.c2s.fin or conn.s2c.fin:
            how.append("FIN")
            stat["fin"] += 1
        else:
            how.append("chưa đóng khi dừng bắt")
            stat["open"] += 1
        if not args.summary:
            print(f"=== Kết nối #{conn.cid} {conn.client[0]}:{conn.client[1]} -> :{args.port}"
                  f"  (đóng: {', '.join(how)})")
        rows = []
        for name, d, arrow in (("c2s", conn.c2s, "C->S"), ("s2c", conn.s2c, "S->C")):
            stream, missing, starts = d.assemble()
            stat["missing"] += missing
            frames, rest, len_err = split_frames(stream, starts)
            stat["frames_" + name] += len(frames)
            stat["segments_" + name] += len(starts)
            for fr in frames:
                type_count[(arrow, TYPE_NAMES.get(fr["type"], "(loại lạ)"))] += 1
                if fr["segments"] > 1:
                    stat["multi_seg"] += 1
                rows.append((fr["ts"], arrow, fr))
            starts_per_seg = collections.Counter(fr["seg"] for fr in frames)
            stat["coalesced_segments"] += sum(1 for v in starts_per_seg.values() if v > 1)
            if len_err:
                stat["len_err_" + name] += 1
                notes["len_err"].append(f"#{conn.cid} {arrow}: {len_err}")
            if rest and not len_err:
                stat["partial_" + name] += 1
                notes["partial_" + name].append(
                    f"#{conn.cid} {arrow}: {len(rest)} byte dở cuối luồng ({', '.join(how)})")
            if missing:
                notes["missing"].append(f"#{conn.cid} {arrow}: thiếu {missing} byte (tcpdump bỏ gói?)")
        if not args.summary:
            for ts, arrow, fr in sorted(rows, key=lambda r: r[0]):
                hdr = fr["header"].hex(" ")
                name = TYPE_NAMES.get(fr["type"], f"0x{fr['type']:02x}?")
                seg = f"  [{fr['segments']} segment]" if fr["segments"] > 1 else ""
                print(f"  {ts - t0:9.4f}s {arrow} [{hdr[:11]} | {hdr[12:]}] {name:9} "
                      f"LEN={fr['len']:<5} '{show_payload(fr['payload'], args.width)}'{seg}")
            print()

    print("=" * 78)
    print(f"TỔNG KẾT  {args.pcap}  (cổng {args.port})")
    print(f"  Kết nối: {stat['conns']} (có SYN: {stat['syn']}); đóng bằng FIN: {stat['fin']}, "
          f"bằng RST: {stat['rst']}, chưa đóng: {stat['open']}")
    print(f"  Khung C->S: {stat['frames_c2s']} trên {stat['segments_c2s']} segment có dữ liệu; "
          f"S->C: {stat['frames_s2c']} trên {stat['segments_s2c']} segment")
    print(f"  Khung trải trên nhiều segment (TCP cắt nhỏ): {stat['multi_seg']}")
    print(f"  Segment chứa từ 2 khung trở lên (khung dính nhau): {stat['coalesced_segments']}")
    print("  Số khung theo loại:")
    for (arrow, name), n in sorted(type_count.items()):
        print(f"    {arrow} {name:10} {n}")
    print(f"  LEN > MAX_PAYLOAD: C->S {stat['len_err_c2s']}, S->C {stat['len_err_s2c']}")
    for n in notes["len_err"][:10]:
        print(f"    {n}")
    print(f"  Khung dở cuối luồng: C->S {stat['partial_c2s']}, S->C {stat['partial_s2c']}")
    for n in (notes["partial_c2s"] + notes["partial_s2c"])[:10]:
        print(f"    {n}")
    print(f"  Byte thiếu do mất gói khi bắt: {stat['missing']}")
    for n in notes["missing"][:5]:
        print(f"    {n}")

    # Đánh giá: server không bao giờ gửi khung sai; khung dở phía server chỉ khi bị RST
    bad_server = stat["len_err_s2c"] + sum(
        1 for n in notes["partial_s2c"] if "RST" not in n)
    ok = bad_server == 0 and stat["missing"] == 0
    print("  KẾT LUẬN: " + ("PASS - mọi khung server gửi đều đúng định dạng và trọn vẹn"
                           if ok else "XEM LẠI - có khung server sai/dở hoặc thiếu byte khi bắt"))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
