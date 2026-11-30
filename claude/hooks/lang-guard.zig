const std = @import("std");
const ranges = @import("word-ranges.zig").ranges;
const V = std.json.Value;
const S = []const u8;
var arena = std.heap.ArenaAllocator.init(std.heap.page_allocator);
const a = std.mem.Allocator{ .ptr = &arena, .vtable = arena.allocator().vtable };
const eq = std.mem.eql;
fn same(x: S, y: S) bool {
    return eq(u8, x, y);
}
fn get(v: V, k: S) V {
    return if (v == .object) v.object.get(k) orelse .null else .null;
}
fn truth(v: V) bool {
    return switch (v) {
        .null => false,
        .bool => v.bool,
        .integer => v.integer != 0,
        .float => v.float != 0,
        .string => v.string.len != 0,
        .array => v.array.items.len != 0,
        .object => v.object.count() != 0,
        .number_string => true,
    };
}
fn str(v: V) !S {
    return if (v == .string) v.string else error.Type;
}
fn env(k: S) S {
    return std.posix.getenv(k) orelse "";
}
fn word(c: u21) bool {
    var lo: usize = 0;
    var hi: usize = ranges.len;
    while (lo < hi) {
        const mid = lo + (hi - lo) / 2;
        const r = ranges[mid];
        if (c < r[0]) hi = mid else if (c > r[1]) lo = mid + 1 else return true;
    }
    return false;
}
fn width(s: S) usize {
    return std.unicode.utf8ByteSequenceLength(s[0]) catch 1;
}
fn cp(s: S) u21 {
    return std.unicode.utf8Decode(s[0..width(s)]) catch 0;
}
fn space(c: u21) bool {
    return switch (c) {
        9...13, 28...32, 0x85, 0xa0, 0x1680, 0x2000...0x200a, 0x2028, 0x2029, 0x202f, 0x205f, 0x3000 => true,
        else => false,
    };
}
const Noise = enum { tag, fence, inline_code, path };
fn endMatch(s: S, kind: Noise) usize {
    switch (kind) {
        .tag => {
            if (s.len < 3 or s[0] != '<' or !std.ascii.isLower(s[1])) return 0;
            const open = std.mem.indexOfScalar(u8, s, '>') orelse return 0;
            var n: usize = 2;
            while (n < open and (word(cp(s[n..])) or s[n] == '-')) n += width(s[n..]);
            // The greedy name capture can backtrack when only a shorter closing tag exists.
            while (n > 1) {
                var pos = open + 1;
                while (std.mem.indexOfPos(u8, s, pos, "</")) |close| {
                    pos = close + 2;
                    if (std.mem.startsWith(u8, s[pos..], s[1..n]) and pos + n - 1 < s.len and s[pos + n - 1] == '>') return pos + n;
                }
                n -= 1;
                while (n > 1 and s[n] & 0xc0 == 0x80) n -= 1;
            }
        },
        .fence, .inline_code => {
            const delim: S = if (kind == .fence) "```" else "`";
            if (std.mem.startsWith(u8, s, delim)) if (std.mem.indexOfPos(u8, s, delim.len, delim)) |end| return end + delim.len;
        },
        .path => {
            const prefix: usize = if (std.mem.startsWith(u8, s, "https://")) 8 else if (std.mem.startsWith(u8, s, "http://")) 7 else 0;
            if (prefix > 0) {
                var n = prefix;
                while (n < s.len and !space(cp(s[n..]))) n += width(s[n..]);
                if (n > prefix) return n;
            }
            var i: usize = if (s[0] == '~' or s[0] == '/') 1 else 0;
            while (i < s.len and (word(cp(s[i..])) or s[i] == '.' or s[i] == '-')) i += width(s[i..]);
            if (i == s.len or s[i] != '/') {
                if (s[0] != '/') return 0;
                i = 0;
            }
            var j = i + 1;
            while (j < s.len and (word(cp(s[j..])) or std.mem.indexOfScalar(u8, "./-", s[j]) != null)) j += width(s[j..]);
            if (j > i + 1) return j;
            if (i > 0 and s[0] == '/' and i > 1) return i + 1;
        },
    }
    return 0;
}
fn classify(input: S, prompt: bool) !?S {
    if (!std.unicode.utf8ValidateSlice(input)) return error.Type;
    var s = input;
    inline for (.{ Noise.tag, Noise.fence, Noise.inline_code, Noise.path }) |kind| {
        var out = std.ArrayList(u8).init(a);
        var i: usize = 0;
        while (i < s.len) {
            const n = endMatch(s[i..], kind);
            if (n > 0) {
                try out.append(' ');
                i += n;
            } else {
                var step = width(s[i..]);
                // Once a plain path prefix failed, none of its suffixes can start a path.
                if (kind == .path and (word(cp(s[i..])) or s[i] == '.' or s[i] == '-')) {
                    while (i + step < s.len and s[i + step] != 'h' and (word(cp(s[i + step ..])) or s[i + step] == '.' or s[i + step] == '-')) step += width(s[i + step ..]);
                }
                try out.appendSlice(s[i..][0..step]);
                i += step;
            }
        }
        s = out.items;
    }
    var cjk: usize = 0;
    var words: usize = 0;
    var latin = false;
    var it = (try std.unicode.Utf8View.init(s)).iterator();
    while (it.nextCodepoint()) |c| {
        if (c >= 0x4e00 and c <= 0x9fff) cjk += 1;
        const letter = c < 128 and std.ascii.isAlphabetic(@intCast(c));
        if (letter and !latin) words += 1;
        latin = letter;
    }
    if ((prompt and cjk >= 2) or (cjk >= 4 and cjk * 10 >= 3 * words)) return "zh";
    if ((cjk == 0 and words >= 12) or (cjk <= 2 and words >= 25)) return "en";
    return null;
}
fn parse(s: S) !V {
    return (try std.json.parseFromSlice(V, a, s, .{ .duplicate_field_behavior = .use_last })).value;
}
fn run() !void {
    const fs = std.fs.cwd();
    const p = try parse(try std.io.getStdIn().readToEndAlloc(a, std.math.maxInt(usize)));
    if (truth(get(p, "agent_id"))) return;
    const event = try str(get(p, "hook_event_name"));
    const id = get(p, "session_id");
    const name = if (truth(id)) try str(id) else "unknown";
    var safe = std.ArrayList(u8).init(a);
    var it = (try std.unicode.Utf8View.init(name)).iterator();
    while (it.nextCodepointSlice()) |c| {
        try safe.appendSlice(if (word(cp(c)) or c[0] == '-') c else "_");
    }
    try safe.appendSlice(".json");
    var root = env("LKI_LANG_GUARD_DIR");
    if (root.len == 0) root = try std.fs.path.join(a, &.{ env("HOME"), ".cache/lki/lang-guard" });
    const path = try std.fs.path.join(a, &.{ root, safe.items });
    if (same(event, "SessionEnd")) {
        try fs.deleteFile(path);
        return;
    }
    const empty = V{ .object = std.json.ObjectMap.init(a) };
    var state = if (fs.readFileAlloc(a, path, std.math.maxInt(usize))) |raw| parse(raw) catch empty else |_| empty;
    if (state != .object) return;
    var output: S = "";
    if (same(event, "UserPromptSubmit")) {
        const prompt = get(p, "prompt");
        const found = try classify(if (truth(prompt)) try str(prompt) else "", true);
        try state.object.put("calls", .{ .integer = 0 });
        if (found) |l| try state.object.put("lang", .{ .string = l });
    } else {
        if (!same(try str(get(state, "lang")), "zh")) return;
        if (same(event, "PostToolUse")) {
            const count = state.object.get("calls") orelse V{ .integer = 0 };
            const next: V = switch (count) {
                .integer => .{ .integer = try std.math.add(i64, count.integer, 1) },
                .bool => .{ .integer = if (count.bool) 2 else 1 },
                .float => .{ .float = count.float + 1 },
                else => return,
            };
            try state.object.put("calls", next);
            if (if (next == .float) @mod(next.float, 8) == 0 else @mod(next.integer, 8) == 0) output = nudge;
        } else if (same(event, "Stop")) {
            if (truth(get(p, "stop_hook_active")) or same(env("CLAUDE_CODE_ENTRYPOINT"), "sdk-cli")) return;
            const l = (try classify(try str(get(p, "last_assistant_message")), false)) orelse return;
            if (same(l, "en")) try std.io.getStdOut().writeAll(stop);
            return;
        } else return;
    }
    try fs.makePath(root);
    var f = try fs.atomicFile(path, .{ .mode = 0o600 });
    defer f.deinit();
    try std.json.stringify(state, .{}, f.file.writer());
    try f.finish();
    try std.io.getStdOut().writeAll(output);
}
pub fn main() void {
    defer arena.deinit();
    run() catch {};
}
const nudge = "{\"hookSpecificOutput\": {\"hookEventName\": \"PostToolUse\", \"additionalContext\": \"The user is writing in Chinese. Keep progress updates and the final reply in Simplified Chinese, even after reading English code or tool output. Do not mention this reminder.\"}}";
const stop = "{\"decision\": \"block\", \"reason\": \"Language drift: the user is writing in Chinese, but this final reply is in English. Restate it in Simplified Chinese now, keeping code, commands, paths and identifiers as they are; do not redo any work. If the English text is itself what the user asked for (for example an English draft), leave it and add one Chinese sentence saying so.\"}";
