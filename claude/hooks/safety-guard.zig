const std = @import("std");
const V = std.json.Value;
const S = []const u8;

var arena = std.heap.ArenaAllocator.init(std.heap.page_allocator);
const alloc = arena.allocator();

const Mode = enum { claude, codex, agy };

const Token = struct {
    text: S,
    raw: S,
    is_op: bool,
    quoted: bool,
};

fn eql(a: S, b: S) bool {
    return std.mem.eql(u8, a, b);
}

fn eqlIgnoreCase(a: S, b: S) bool {
    return std.ascii.eqlIgnoreCase(a, b);
}

fn containsIgnoreCase(haystack: S, needle: S) bool {
    if (needle.len == 0) return true;
    if (needle.len > haystack.len) return false;
    var i: usize = 0;
    while (i + needle.len <= haystack.len) : (i += 1) {
        if (std.ascii.eqlIgnoreCase(haystack[i .. i + needle.len], needle)) return true;
    }
    return false;
}

fn basename(path: S) S {
    if (std.mem.lastIndexOfScalar(u8, path, '/')) |idx| {
        return path[idx + 1 ..];
    }
    return path;
}

fn getObj(v: V, k: S) ?V {
    if (v != .object) return null;
    return v.object.get(k);
}

fn asStr(v: ?V) ?S {
    const val = v orelse return null;
    return if (val == .string) val.string else null;
}

fn isSpace(c: u8) bool {
    return c == ' ' or c == '\t' or c == '\r' or c == '\n';
}

fn isIdentChar(c: u8) bool {
    return std.ascii.isAlphanumeric(c) or c == '_';
}

fn isTokenChar(c: u8, allow_hyphen: bool, allow_underscore: bool) bool {
    if (std.ascii.isAlphanumeric(c)) return true;
    if (allow_hyphen and c == '-') return true;
    if (allow_underscore and c == '_') return true;
    return false;
}

fn isLeftBound(s: S, idx: usize) bool {
    if (idx == 0) return true;
    return !isIdentChar(s[idx - 1]);
}

fn isRightBound(s: S, end: usize, allow_hyphen: bool) bool {
    if (end >= s.len) return true;
    return !isTokenChar(s[end], allow_hyphen, true);
}

fn charClassCount(body: S) u8 {
    var has_lower = false;
    var has_upper = false;
    var has_digit = false;
    for (body) |c| {
        if (c >= 'a' and c <= 'z') has_lower = true else if (c >= 'A' and c <= 'Z') has_upper = true else if (c >= '0' and c <= '9') has_digit = true;
    }
    var count: u8 = 0;
    if (has_lower) count += 1;
    if (has_upper) count += 1;
    if (has_digit) count += 1;
    return count;
}

fn isLikelyPlaceholder(body: S) bool {
    var seen = [_]bool{false} ** 128;
    var unique: usize = 0;
    for (body) |c| {
        if (c < 128 and !seen[c]) {
            seen[c] = true;
            unique += 1;
        }
    }
    if (unique <= 3) return true;
    const markers = [_]S{
        "placeholder",
        "example",
        "dummy",
        "your_key",
        "your-key",
        "your_token",
        "your-token",
        "redacted",
        "changeme",
        "replace_me",
        "replace-me",
        "xxxxxxxx",
        "00000000",
        "11111111",
    };
    for (markers) |m| {
        if (containsIgnoreCase(body, m)) return true;
    }
    return false;
}

fn matchPrefixToken(
    s: S,
    idx: usize,
    prefix: S,
    min_len: usize,
    exact_len: ?usize,
    allow_hyphen: bool,
    allow_underscore: bool,
    upper_digit_only: bool,
    min_classes: u8,
) bool {
    if (!isLeftBound(s, idx)) return false;
    if (!std.mem.startsWith(u8, s[idx..], prefix)) return false;
    const start = idx + prefix.len;
    var end = start;
    while (end < s.len) : (end += 1) {
        const c = s[end];
        if (upper_digit_only) {
            if (!((c >= 'A' and c <= 'Z') or (c >= '0' and c <= '9'))) break;
        } else {
            if (!isTokenChar(c, allow_hyphen, allow_underscore)) break;
        }
    }
    const body = s[start..end];
    if (exact_len) |ex| {
        if (body.len != ex) return false;
    } else {
        if (body.len < min_len) return false;
    }
    if (!isRightBound(s, end, allow_hyphen)) return false;
    if (charClassCount(body) < min_classes) return false;
    if (isLikelyPlaceholder(body)) return false;
    return true;
}

fn detectSecretLeak(cmd: S) ?S {
    // PEM private key header (literal uppercase label only, never regex wildcards).
    var pos: usize = 0;
    while (std.mem.indexOfPos(u8, cmd, pos, "-----BEGIN ")) |begin_idx| {
        const label_start = begin_idx + "-----BEGIN ".len;
        if (std.mem.indexOfPos(u8, cmd, label_start, "PRIVATE KEY-----")) |end_idx| {
            if (end_idx - label_start <= 24) {
                var valid_label = true;
                for (cmd[label_start..end_idx]) |c| {
                    if (!((c >= 'A' and c <= 'Z') or c == ' ')) {
                        valid_label = false;
                        break;
                    }
                }
                if (valid_label) {
                    return "[lki-safety-guard] Blocked plaintext private key (PEM) in shell command. Use Keychain or file references instead of inline secrets.";
                }
            }
        }
        pos = begin_idx + 11;
    }

    var i: usize = 0;
    while (i < cmd.len) : (i += 1) {
        const c = cmd[i];
        switch (c) {
            's' => {
                if (matchPrefixToken(cmd, i, "sk-proj-", 20, null, true, true, false, 2))
                    return "[lki-safety-guard] Blocked plaintext secret (sk-proj-*) in shell command. Use Keychain or env vars instead of inline secrets.";
                if (matchPrefixToken(cmd, i, "sk-ant-", 20, null, true, true, false, 2))
                    return "[lki-safety-guard] Blocked plaintext secret (sk-ant-*) in shell command. Use Keychain or env vars instead of inline secrets.";
                if (matchPrefixToken(cmd, i, "sk-live-", 16, null, true, true, false, 2))
                    return "[lki-safety-guard] Blocked plaintext secret (sk-live-*) in shell command. Use Keychain or env vars instead of inline secrets.";
                if (matchPrefixToken(cmd, i, "sk_live_", 20, null, false, false, false, 2))
                    return "[lki-safety-guard] Blocked plaintext secret (sk_live_*) in shell command. Use Keychain or env vars instead of inline secrets.";
                if (matchPrefixToken(cmd, i, "sk-", 20, null, false, false, false, 2))
                    return "[lki-safety-guard] Blocked plaintext secret (sk-*) in shell command. Use Keychain or env vars instead of inline secrets.";
            },
            'r' => {
                if (matchPrefixToken(cmd, i, "rk_live_", 20, null, false, false, false, 2))
                    return "[lki-safety-guard] Blocked plaintext secret (rk_live_*) in shell command. Use Keychain or env vars instead of inline secrets.";
            },
            'g' => {
                const gh_prefixes = [_]struct { p: S, msg: S }{
                    .{ .p = "ghp_", .msg = "[lki-safety-guard] Blocked plaintext GitHub token (ghp_*) in shell command. Use gh auth or Keychain instead of inline secrets." },
                    .{ .p = "gho_", .msg = "[lki-safety-guard] Blocked plaintext GitHub token (gho_*) in shell command. Use gh auth or Keychain instead of inline secrets." },
                    .{ .p = "ghu_", .msg = "[lki-safety-guard] Blocked plaintext GitHub token (ghu_*) in shell command. Use gh auth or Keychain instead of inline secrets." },
                    .{ .p = "ghs_", .msg = "[lki-safety-guard] Blocked plaintext GitHub token (ghs_*) in shell command. Use gh auth or Keychain instead of inline secrets." },
                    .{ .p = "ghr_", .msg = "[lki-safety-guard] Blocked plaintext GitHub token (ghr_*) in shell command. Use gh auth or Keychain instead of inline secrets." },
                };
                for (gh_prefixes) |item| {
                    if (matchPrefixToken(cmd, i, item.p, 30, null, false, false, false, 2)) return item.msg;
                }
                if (matchPrefixToken(cmd, i, "github_pat_", 30, null, false, true, false, 2))
                    return "[lki-safety-guard] Blocked plaintext GitHub token (github_pat_*) in shell command. Use gh auth or Keychain instead of inline secrets.";
            },
            'x' => {
                if (isLeftBound(cmd, i) and i + 5 < cmd.len and std.mem.startsWith(u8, cmd[i..], "xox")) {
                    const kind = cmd[i + 3];
                    if ((kind == 'b' or kind == 'p' or kind == 'a' or kind == 'r' or kind == 's') and cmd[i + 4] == '-') {
                        var j = i + 5;
                        var digits: usize = 0;
                        while (j < cmd.len and std.ascii.isDigit(cmd[j])) : (j += 1) digits += 1;
                        if (digits >= 6 and j < cmd.len and cmd[j] == '-') {
                            j += 1;
                            const rest_start = j;
                            while (j < cmd.len and isTokenChar(cmd[j], true, false)) : (j += 1) {}
                            const rest = cmd[rest_start..j];
                            if (rest.len >= 10 and isRightBound(cmd, j, true) and !isLikelyPlaceholder(cmd[i + 5 .. j])) {
                                return "[lki-safety-guard] Blocked plaintext Slack token (xox*-*) in shell command. Use Keychain or env vars instead of inline secrets.";
                            }
                        }
                    }
                }
            },
            'A' => {
                if (matchPrefixToken(cmd, i, "AKIA", 16, 16, false, false, true, 2))
                    return "[lki-safety-guard] Blocked plaintext AWS access key (AKIA*) in shell command. Use Keychain or env vars instead of inline secrets.";
                if (matchPrefixToken(cmd, i, "AIza", 35, 35, true, true, false, 2))
                    return "[lki-safety-guard] Blocked plaintext Google API key (AIza*) in shell command. Use Keychain or env vars instead of inline secrets.";
            },
            else => {},
        }
    }
    return null;
}

const HeredocSpec = struct {
    delim: S,
    strip_tabs: bool,
};

fn parseHeredocMarker(cmd: S, start: usize) ?struct { spec: HeredocSpec, next: usize } {
    if (start + 2 > cmd.len or cmd[start] != '<' or cmd[start + 1] != '<') return null;
    if (start > 0 and cmd[start - 1] == '<') return null;
    if (start + 2 < cmd.len and cmd[start + 2] == '<') return null; // <<< here-string
    var i = start + 2;
    var strip_tabs = false;
    if (i < cmd.len and cmd[i] == '-') {
        strip_tabs = true;
        i += 1;
    }
    while (i < cmd.len and (cmd[i] == ' ' or cmd[i] == '\t')) : (i += 1) {}
    if (i >= cmd.len) return null;

    var buf = std.ArrayList(u8).init(alloc);
    if (cmd[i] == '\'' or cmd[i] == '"') {
        const q = cmd[i];
        i += 1;
        while (i < cmd.len and cmd[i] != q and cmd[i] != '\n') : (i += 1) {
            buf.append(cmd[i]) catch return null;
        }
        if (i >= cmd.len or cmd[i] != q or buf.items.len == 0) return null;
        i += 1;
    } else {
        while (i < cmd.len) : (i += 1) {
            const c = cmd[i];
            if (c == '\\' and i + 1 < cmd.len and cmd[i + 1] != '\n') {
                i += 1;
                buf.append(cmd[i]) catch return null;
                continue;
            }
            if (std.ascii.isAlphanumeric(c) or c == '_' or c == '-' or c == '.') {
                buf.append(c) catch return null;
            } else break;
        }
        if (buf.items.len == 0) return null;
    }
    return .{ .spec = .{ .delim = buf.items, .strip_tabs = strip_tabs }, .next = i };
}

fn stripHeredocBodies(cmd: S) !S {
    var out = std.ArrayList(u8).init(alloc);
    var pending = std.ArrayList(HeredocSpec).init(alloc);
    var quote: u8 = 0;
    var i: usize = 0;

    while (i < cmd.len) {
        const c = cmd[i];
        if (c == '\n' and pending.items.len > 0) {
            try out.append('\n');
            i += 1;
            for (pending.items) |hd| {
                while (i < cmd.len) {
                    const line_end = std.mem.indexOfScalarPos(u8, cmd, i, '\n') orelse cmd.len;
                    const line = cmd[i..line_end];
                    const trimmed = if (hd.strip_tabs) std.mem.trimLeft(u8, line, "\t") else line;
                    const closes = eql(trimmed, hd.delim);
                    i = if (line_end < cmd.len) line_end + 1 else cmd.len;
                    if (closes) break;
                }
            }
            pending.clearRetainingCapacity();
            continue;
        }
        if (c == '\\' and quote != '\'' and i + 1 < cmd.len) {
            try out.append(c);
            try out.append(cmd[i + 1]);
            i += 2;
            continue;
        }
        if (quote != 0) {
            try out.append(c);
            if (c == quote) quote = 0;
            i += 1;
            continue;
        }
        if (c == '\'' or c == '"') {
            quote = c;
            try out.append(c);
            i += 1;
            continue;
        }
        if (c == '#' and (i == 0 or isSpace(cmd[i - 1]) or cmd[i - 1] == ';' or cmd[i - 1] == '&' or cmd[i - 1] == '|')) {
            const line_end = std.mem.indexOfScalarPos(u8, cmd, i, '\n') orelse cmd.len;
            i = line_end;
            continue;
        }
        if (c == '<') {
            if (parseHeredocMarker(cmd, i)) |m| {
                try pending.append(m.spec);
                try out.appendSlice(cmd[i..m.next]);
                i = m.next;
                continue;
            }
        }
        try out.append(c);
        i += 1;
    }
    return out.items;
}

fn tokenize(cmd: S) ![]Token {
    var tokens = std.ArrayList(Token).init(alloc);
    var i: usize = 0;

    while (i < cmd.len) {
        // Skip horizontal whitespace.
        while (i < cmd.len and (cmd[i] == ' ' or cmd[i] == '\t' or cmd[i] == '\r')) : (i += 1) {}
        if (i >= cmd.len) break;

        const c = cmd[i];
        // Shell comments at token boundary.
        if (c == '#') {
            while (i < cmd.len and cmd[i] != '\n') : (i += 1) {}
            continue;
        }
        // Control operators.
        if (c == '\n' or c == ';') {
            try tokens.append(.{ .text = cmd[i .. i + 1], .raw = cmd[i .. i + 1], .is_op = true, .quoted = false });
            i += 1;
            continue;
        }
        if (c == '&' or c == '|') {
            if (i + 1 < cmd.len and (cmd[i + 1] == c or (c == '|' and cmd[i + 1] == '&'))) {
                try tokens.append(.{ .text = cmd[i .. i + 2], .raw = cmd[i .. i + 2], .is_op = true, .quoted = false });
                i += 2;
            } else {
                try tokens.append(.{ .text = cmd[i .. i + 1], .raw = cmd[i .. i + 1], .is_op = true, .quoted = false });
                i += 1;
            }
            continue;
        }
        if (c == '(' or c == ')') {
            try tokens.append(.{ .text = cmd[i .. i + 1], .raw = cmd[i .. i + 1], .is_op = true, .quoted = false });
            i += 1;
            continue;
        }

        const raw_start = i;
        var buf = std.ArrayList(u8).init(alloc);
        var quoted = false;

        while (i < cmd.len) {
            const ch = cmd[i];
            if (ch == ' ' or ch == '\t' or ch == '\r' or ch == '\n' or ch == ';' or ch == '&' or ch == '|' or ch == '(' or ch == ')') {
                break;
            }
            if (ch == '\'') {
                quoted = true;
                i += 1;
                while (i < cmd.len and cmd[i] != '\'') : (i += 1) {
                    try buf.append(cmd[i]);
                }
                if (i < cmd.len) i += 1;
            } else if (ch == '"') {
                quoted = true;
                i += 1;
                while (i < cmd.len and cmd[i] != '"') {
                    if (cmd[i] == '\\' and i + 1 < cmd.len) {
                        const nxt = cmd[i + 1];
                        if (nxt == '"' or nxt == '\\' or nxt == '$' or nxt == '`') {
                            try buf.append(nxt);
                            i += 2;
                            continue;
                        }
                    }
                    if (cmd[i] == '$' and i + 1 < cmd.len and cmd[i + 1] == '(') {
                        // Consume nested $(...) inside double quotes cleanly.
                        const sub_start = i;
                        i += 2;
                        var depth: usize = 1;
                        var sq: u8 = 0;
                        while (i < cmd.len and depth > 0) : (i += 1) {
                            const sc = cmd[i];
                            if (sq != 0) {
                                if (sc == '\\' and sq == '"' and i + 1 < cmd.len) {
                                    i += 1;
                                } else if (sc == sq) {
                                    sq = 0;
                                }
                            } else if (sc == '\'' or sc == '"') {
                                sq = sc;
                            } else if (sc == '(') {
                                depth += 1;
                            } else if (sc == ')') {
                                depth -= 1;
                            }
                        }
                        try buf.appendSlice(cmd[sub_start..i]);
                        continue;
                    }
                    try buf.append(cmd[i]);
                    i += 1;
                }
                if (i < cmd.len) i += 1;
            } else if (ch == '\\' and i + 1 < cmd.len) {
                if (cmd[i + 1] == '\n') {
                    i += 2;
                } else {
                    try buf.append(cmd[i + 1]);
                    i += 2;
                }
            } else if (ch == '$' and i + 1 < cmd.len and cmd[i + 1] == '(') {
                const sub_start = i;
                i += 2;
                var depth: usize = 1;
                var sq: u8 = 0;
                while (i < cmd.len and depth > 0) : (i += 1) {
                    const sc = cmd[i];
                    if (sq != 0) {
                        if (sc == '\\' and sq == '"' and i + 1 < cmd.len) {
                            i += 1;
                        } else if (sc == sq) {
                            sq = 0;
                        }
                    } else if (sc == '\'' or sc == '"') {
                        sq = sc;
                    } else if (sc == '(') {
                        depth += 1;
                    } else if (sc == ')') {
                        depth -= 1;
                    }
                }
                try buf.appendSlice(cmd[sub_start..i]);
            } else if (ch == '`') {
                const bt_start = i;
                i += 1;
                while (i < cmd.len and cmd[i] != '`') : (i += 1) {
                    if (cmd[i] == '\\' and i + 1 < cmd.len) i += 1;
                }
                if (i < cmd.len) i += 1;
                try buf.appendSlice(cmd[bt_start..i]);
            } else {
                try buf.append(ch);
                i += 1;
            }
        }
        try tokens.append(.{
            .text = buf.items,
            .raw = cmd[raw_start..i],
            .is_op = false,
            .quoted = quoted,
        });
    }
    return tokens.items;
}

fn isEnvAssignment(word: S) bool {
    const eq_idx = std.mem.indexOfScalar(u8, word, '=') orelse return false;
    if (eq_idx == 0) return false;
    if (!std.ascii.isAlphabetic(word[0]) and word[0] != '_') return false;
    for (word[1..eq_idx]) |c| {
        if (!isIdentChar(c)) return false;
    }
    return true;
}

fn extractCommandSubstitutions(s: S) ![]S {
    var subs = std.ArrayList(S).init(alloc);
    var i: usize = 0;
    var in_single = false;
    while (i < s.len) {
        const c = s[i];
        if (c == '\\' and !in_single and i + 1 < s.len) {
            i += 2;
            continue;
        }
        if (c == '\'') {
            in_single = !in_single;
            i += 1;
            continue;
        }
        if (!in_single and c == '$' and i + 1 < s.len and s[i + 1] == '(') {
            // Skip arithmetic $(( ... ))
            if (i + 2 < s.len and s[i + 2] == '(') {
                i += 3;
                continue;
            }
            const start = i + 2;
            i = start;
            var depth: usize = 1;
            var sq: u8 = 0;
            while (i < s.len and depth > 0) : (i += 1) {
                const sc = s[i];
                if (sq != 0) {
                    if (sc == '\\' and sq == '"' and i + 1 < s.len) {
                        i += 1;
                    } else if (sc == sq) {
                        sq = 0;
                    }
                } else if (sc == '\'' or sc == '"') {
                    sq = sc;
                } else if (sc == '(') {
                    depth += 1;
                } else if (sc == ')') {
                    depth -= 1;
                }
            }
            if (depth == 0 and i > start) {
                try subs.append(s[start .. i - 1]);
            }
            continue;
        }
        if (!in_single and c == '`') {
            const start = i + 1;
            i = start;
            while (i < s.len and s[i] != '`') : (i += 1) {
                if (s[i] == '\\' and i + 1 < s.len) i += 1;
            }
            if (i < s.len and i > start) {
                try subs.append(s[start..i]);
                i += 1;
            }
            continue;
        }
        i += 1;
    }
    return subs.items;
}

fn subHasDynamicPidLookup(sub: S) bool {
    const toks = tokenize(sub) catch return false;
    var seg_start = true;
    for (toks) |t| {
        if (t.is_op) {
            seg_start = true;
            continue;
        }
        if (!seg_start) continue;
        if (isEnvAssignment(t.text)) continue;
        const b = basename(t.text);
        if (eql(b, "command") or eql(b, "sudo") or eql(b, "env") or eql(b, "exec")) continue;
        if (eql(b, "lsof") or eql(b, "pgrep") or eql(b, "pidof") or eql(b, "ps")) return true;
        seg_start = false;
    }
    return false;
}

fn isProtectedBranch(ref: S) bool {
    var target = ref;
    if (target.len > 0 and target[0] == '+') target = target[1..];
    if (std.mem.lastIndexOfScalar(u8, target, ':')) |colon| {
        target = target[colon + 1 ..];
    }
    return eql(target, "main") or eql(target, "master") or eql(target, "refs/heads/main") or eql(target, "refs/heads/master");
}

fn readGitCurrentBranch(start_dir: S, git_dir_override: ?S) ?S {
    const fs = std.fs.cwd();
    if (git_dir_override) |gd| {
        const head_path = std.fs.path.join(alloc, &.{ gd, "HEAD" }) catch return null;
        return parseHeadFile(fs, head_path);
    }
    var cur = start_dir;
    if (cur.len == 0) return null;
    var hops: usize = 0;
    while (hops < 32) : (hops += 1) {
        const dot_git = std.fs.path.join(alloc, &.{ cur, ".git" }) catch return null;
        if (fs.statFile(dot_git)) |st| {
            if (st.kind == .directory) {
                const head_path = std.fs.path.join(alloc, &.{ dot_git, "HEAD" }) catch return null;
                return parseHeadFile(fs, head_path);
            } else if (st.kind == .file) {
                const content = fs.readFileAlloc(alloc, dot_git, 4096) catch return null;
                const trimmed = std.mem.trim(u8, content, " \t\r\n");
                if (std.mem.startsWith(u8, trimmed, "gitdir:")) {
                    const gd_raw = std.mem.trim(u8, trimmed["gitdir:".len..], " \t");
                    const gd_path = if (std.fs.path.isAbsolute(gd_raw)) gd_raw else (std.fs.path.join(alloc, &.{ cur, gd_raw }) catch return null);
                    const head_path = std.fs.path.join(alloc, &.{ gd_path, "HEAD" }) catch return null;
                    return parseHeadFile(fs, head_path);
                }
                return null;
            }
        } else |_| {}
        const parent = std.fs.path.dirname(cur) orelse break;
        if (eql(parent, cur)) break;
        cur = parent;
    }
    return null;
}

fn parseHeadFile(fs: std.fs.Dir, head_path: S) ?S {
    const content = fs.readFileAlloc(alloc, head_path, 4096) catch return null;
    const trimmed = std.mem.trim(u8, content, " \t\r\n");
    if (std.mem.startsWith(u8, trimmed, "ref:")) {
        return std.mem.trim(u8, trimmed["ref:".len..], " \t");
    }
    return null;
}

fn resolveDir(base_cwd: S, override_dir: ?S) S {
    const ov = override_dir orelse return base_cwd;
    if (ov.len == 0) return base_cwd;
    if (std.fs.path.isAbsolute(ov)) return ov;
    if (base_cwd.len == 0) return ov;
    return std.fs.path.join(alloc, &.{ base_cwd, ov }) catch ov;
}

fn checkGitPush(args: []const Token, cwd: S) ?S {
    var i: usize = 1;
    var dash_c_dir: ?S = null;
    var git_dir_ov: ?S = null;

    while (i < args.len) : (i += 1) {
        const w = args[i].text;
        if (eql(w, "--")) {
            i += 1;
            break;
        }
        if (w.len == 0 or w[0] != '-') break;
        if (eql(w, "-C")) {
            if (i + 1 < args.len) {
                dash_c_dir = resolveDir(cwd, args[i + 1].text);
                i += 1;
            }
        } else if (eql(w, "--git-dir")) {
            if (i + 1 < args.len) {
                git_dir_ov = resolveDir(dash_c_dir orelse cwd, args[i + 1].text);
                i += 1;
            }
        } else if (std.mem.startsWith(u8, w, "--git-dir=")) {
            git_dir_ov = resolveDir(dash_c_dir orelse cwd, w["--git-dir=".len..]);
        } else if (eql(w, "-c") or eql(w, "--work-tree") or eql(w, "--namespace") or eql(w, "--config-env") or eql(w, "--super-prefix")) {
            if (i + 1 < args.len) i += 1;
        }
    }
    if (i >= args.len or !eql(args[i].text, "push")) return null;
    i += 1;

    var is_force = false;
    var is_dry_run = false;
    var is_all_or_mirror = false;
    var pos_args = std.ArrayList(S).init(alloc);
    var after_dd = false;

    while (i < args.len) : (i += 1) {
        const w = args[i].text;
        if (!after_dd and eql(w, "--")) {
            after_dd = true;
            continue;
        }
        if (!after_dd and w.len > 1 and w[0] == '-') {
            if (eql(w, "-n") or eql(w, "--dry-run")) {
                is_dry_run = true;
            } else if (eql(w, "-f") or eql(w, "--force") or eql(w, "--force-with-lease") or std.mem.startsWith(u8, w, "--force-with-lease=")) {
                is_force = true;
            } else if (eql(w, "--all") or eql(w, "--mirror")) {
                is_all_or_mirror = true;
            } else if (eql(w, "--repo") or eql(w, "--receive-pack") or eql(w, "--exec") or eql(w, "-o") or eql(w, "--push-option")) {
                if (i + 1 < args.len) i += 1;
            } else if (w[1] != '-') {
                // Combined short options like -fu, -fn, -uf
                for (w[1..]) |sc| {
                    if (sc == 'f') is_force = true;
                    if (sc == 'n') is_dry_run = true;
                }
            }
            continue;
        }
        pos_args.append(w) catch return null;
    }

    if (is_dry_run) return null;

    if (is_force and is_all_or_mirror) {
        return "[lki-safety-guard] Blocked force push with --all/--mirror (can overwrite main/master). Push only your feature branch.";
    }

    if (pos_args.items.len >= 2) {
        for (pos_args.items[1..]) |refspec| {
            const ref_forced = refspec.len > 0 and refspec[0] == '+';
            if ((is_force or ref_forced) and isProtectedBranch(refspec)) {
                return "[lki-safety-guard] Blocked force push to main/master. Force pushing protected branches is forbidden.";
            }
        }
        return null;
    }

    if (is_force) {
        // Explicit single arg could still be a refspec if user typed `git push --force main` (unusual) or remote (`origin`).
        // Check current HEAD branch via .git/HEAD without spawning git.
        const base_dir = if (cwd.len > 0) cwd else (std.process.getCwdAlloc(alloc) catch "");
        const effective_dir = dash_c_dir orelse base_dir;
        if (readGitCurrentBranch(effective_dir, git_dir_ov)) |branch| {
            if (isProtectedBranch(branch)) {
                return "[lki-safety-guard] Blocked force push while checked out on main/master. Switch to a feature branch first.";
            }
        }
    }
    return null;
}

fn checkGhApiMergeQueue(args: []const Token, cwd: S) ?S {
    // Find subcommand (skip leading global flags).
    var i: usize = 1;
    while (i < args.len and args[i].text.len > 0 and args[i].text[0] == '-') : (i += 1) {}
    if (i >= args.len or !eql(args[i].text, "api")) return null;
    i += 1;

    var explicit_method: ?S = null;
    var has_write_flag = false;
    var is_graphql = false;
    var mentions_mq = false;
    var has_mutation = false;
    var has_query = false;
    var input_path: ?S = null;

    while (i < args.len) : (i += 1) {
        const w = args[i].text;
        if (containsIgnoreCase(w, "merge_queue") or containsIgnoreCase(w, "mergequeue")) {
            mentions_mq = true;
        }
        if (containsIgnoreCase(w, "mutation") or containsIgnoreCase(w, "createRepositoryRuleset") or containsIgnoreCase(w, "updateRepositoryRuleset") or containsIgnoreCase(w, "enableMergeQueue")) {
            has_mutation = true;
        }
        if (containsIgnoreCase(w, "query")) {
            has_query = true;
        }

        if (eql(w, "-X") or eql(w, "--method")) {
            if (i + 1 < args.len) {
                i += 1;
                explicit_method = args[i].text;
            }
            continue;
        }
        if (std.mem.startsWith(u8, w, "--method=")) {
            explicit_method = w["--method=".len..];
            continue;
        }
        if (eql(w, "-f") or eql(w, "-F") or eql(w, "--field") or eql(w, "--raw-field") or
            std.mem.startsWith(u8, w, "-f") or std.mem.startsWith(u8, w, "-F") or
            std.mem.startsWith(u8, w, "--field=") or std.mem.startsWith(u8, w, "--raw-field="))
        {
            has_write_flag = true;
            if ((eql(w, "-f") or eql(w, "-F") or eql(w, "--field") or eql(w, "--raw-field")) and i + 1 < args.len) {
                i += 1;
                const val = args[i].text;
                if (containsIgnoreCase(val, "merge_queue") or containsIgnoreCase(val, "mergequeue")) mentions_mq = true;
                if (containsIgnoreCase(val, "mutation") or containsIgnoreCase(val, "createRepositoryRuleset") or containsIgnoreCase(val, "updateRepositoryRuleset") or containsIgnoreCase(val, "enableMergeQueue")) has_mutation = true;
                if (containsIgnoreCase(val, "query")) has_query = true;
            }
            continue;
        }
        if (eql(w, "--input")) {
            has_write_flag = true;
            if (i + 1 < args.len) {
                i += 1;
                input_path = args[i].text;
            }
            continue;
        }
        if (std.mem.startsWith(u8, w, "--input=")) {
            has_write_flag = true;
            input_path = w["--input=".len..];
            continue;
        }
        if (eql(w, "graphql") or eql(w, "/graphql")) {
            is_graphql = true;
        }
    }

    // If --input points to a small local JSON file, inspect it for merge_queue rules.
    if (input_path) |ip| {
        if (!eql(ip, "-")) {
            const full = resolveDir(cwd, ip);
            if (std.fs.cwd().readFileAlloc(alloc, full, 65536)) |body| {
                if (containsIgnoreCase(body, "merge_queue") or containsIgnoreCase(body, "mergequeue")) mentions_mq = true;
                if (containsIgnoreCase(body, "mutation") or containsIgnoreCase(body, "createRepositoryRuleset") or containsIgnoreCase(body, "updateRepositoryRuleset") or containsIgnoreCase(body, "enableMergeQueue")) has_mutation = true;
                if (containsIgnoreCase(body, "query")) has_query = true;
            } else |_| {}
        }
    }

    if (!mentions_mq) return null;

    if (is_graphql) {
        if (has_mutation or !has_query) {
            return "[lki-safety-guard] Blocked enabling GitHub Merge Queue via gh api graphql. Enabling Merge Queue is forbidden.";
        }
        return null;
    }

    if (explicit_method) |m| {
        if (eqlIgnoreCase(m, "GET") or eqlIgnoreCase(m, "HEAD")) return null;
        return "[lki-safety-guard] Blocked enabling GitHub Merge Queue via gh api. Enabling Merge Queue is forbidden.";
    }

    if (has_write_flag) {
        return "[lki-safety-guard] Blocked enabling GitHub Merge Queue via gh api. Enabling Merge Queue is forbidden.";
    }
    return null;
}

fn xargsTargetsKill(tail: []const Token) bool {
    var i: usize = 0;
    while (i < tail.len) : (i += 1) {
        const w = tail[i].text;
        if (eql(w, "--")) {
            i += 1;
            break;
        }
        if (w.len == 0 or w[0] != '-') break;
        // Options taking a separate argument.
        if (eql(w, "-I") or eql(w, "-J") or eql(w, "-L") or eql(w, "-n") or eql(w, "-P") or eql(w, "-s") or eql(w, "-d") or eql(w, "-E") or eql(w, "-a")) {
            if (i + 1 < tail.len) i += 1;
        }
    }
    if (i >= tail.len) return false;
    // Skip wrappers after xargs (e.g., `xargs sudo kill`).
    while (i < tail.len) : (i += 1) {
        const b = basename(tail[i].text);
        if (eql(b, "sudo") or eql(b, "command") or eql(b, "env")) continue;
        return eql(b, "kill") or eql(b, "pkill") or eql(b, "killall");
    }
    return false;
}

fn checkCommands(cmd: S, cwd: S, depth: u8) ?S {
    if (depth > 3) return null;
    const stripped = stripHeredocBodies(cmd) catch return null;

    // Inspect nested command substitutions $(...) and `...` as commands too.
    if (extractCommandSubstitutions(stripped)) |subs| {
        for (subs) |sub| {
            if (checkCommands(sub, cwd, depth + 1)) |reason| return reason;
        }
    } else |_| {}

    const tokens = tokenize(stripped) catch return null;
    var seg = std.ArrayList(Token).init(alloc);
    var pipe_pid_probe = false;

    var idx: usize = 0;
    while (idx <= tokens.len) : (idx += 1) {
        const is_end = idx == tokens.len;
        const is_op = !is_end and tokens[idx].is_op;
        if (!is_end and !is_op) {
            seg.append(tokens[idx]) catch return null;
            continue;
        }

        const op_text: S = if (is_op) tokens[idx].text else ";";
        const is_pipe = eql(op_text, "|") or eql(op_text, "|&");

        var args = seg.items;
        // Strip leading env assignments and prefix wrappers (`sudo`, `env`, `command`, `exec`, `nohup`, `time`).
        var start: usize = 0;
        while (start < args.len) {
            const w = args[start].text;
            if (isEnvAssignment(w)) {
                start += 1;
                continue;
            }
            const b = basename(w);
            if (eql(b, "command") or eql(b, "exec") or eql(b, "nohup") or eql(b, "time")) {
                start += 1;
                if (start < args.len and eql(args[start].text, "--")) start += 1;
                continue;
            }
            if (eql(b, "sudo")) {
                start += 1;
                while (start < args.len and args[start].text.len > 0 and args[start].text[0] == '-') {
                    const sw = args[start].text;
                    start += 1;
                    if (eql(sw, "-u") or eql(sw, "-g") or eql(sw, "-h") or eql(sw, "-p") or eql(sw, "-C")) {
                        if (start < args.len) start += 1;
                    }
                }
                continue;
            }
            if (eql(b, "env")) {
                start += 1;
                while (start < args.len) {
                    const ew = args[start].text;
                    if (eql(ew, "-u") or eql(ew, "-C") or eql(ew, "-S")) {
                        start += 1;
                        if (start < args.len) start += 1;
                        continue;
                    }
                    if (ew.len > 0 and ew[0] == '-') {
                        start += 1;
                        continue;
                    }
                    if (isEnvAssignment(ew)) {
                        start += 1;
                        continue;
                    }
                    break;
                }
                continue;
            }
            break;
        }
        args = args[start..];

        if (args.len > 0) {
            const exe = basename(args[0].text);
            const tail = args[1..];

            // Rule 1a: pkill / killall in executable position.
            if (eql(exe, "pkill") or eql(exe, "killall")) {
                return "[lki-safety-guard] Blocked blind process kill (pkill/killall). Identify and kill only a specific PID this session started.";
            }

            // Rule 1b: kill with dynamic command substitution $(lsof ...), $(pgrep ...), $(pidof ...).
            if (eql(exe, "kill")) {
                for (tail) |arg| {
                    if (extractCommandSubstitutions(arg.raw)) |subs| {
                        for (subs) |sub| {
                            if (subHasDynamicPidLookup(sub)) {
                                return "[lki-safety-guard] Blocked dynamic/port-based kill ($(lsof/pgrep/pidof)). Verify the exact PID first and run kill <PID>.";
                            }
                        }
                    } else |_| {}
                }
            }

            // Rule 1c: pgrep/lsof/pidof/(ps|grep) ... | xargs kill
            if (pipe_pid_probe and eql(exe, "xargs") and xargsTargetsKill(tail)) {
                return "[lki-safety-guard] Blocked piped blind kill (pgrep/lsof | xargs kill). Verify the exact PID first and run kill <PID>.";
            }

            // Rule 2: git push --force / --force-with-lease / +ref to main/master
            if (eql(exe, "git")) {
                if (checkGitPush(args, cwd)) |reason| return reason;
            }

            // Rule 3: gh api enabling GitHub Merge Queue
            if (eql(exe, "gh")) {
                if (checkGhApiMergeQueue(args, cwd)) |reason| return reason;
            }

            // Unwrap sh/bash/zsh -c '<script>'
            if (eql(exe, "sh") or eql(exe, "bash") or eql(exe, "zsh") or eql(exe, "dash") or eql(exe, "ksh")) {
                var ti: usize = 0;
                while (ti < tail.len) : (ti += 1) {
                    const tw = tail[ti].text;
                    if (tw.len > 1 and tw[0] == '-' and tw[1] != '-' and std.mem.indexOfScalar(u8, tw[1..], 'c') != null) {
                        if (ti + 1 < tail.len) {
                            if (checkCommands(tail[ti + 1].text, cwd, depth + 1)) |reason| return reason;
                        }
                        break;
                    }
                    if (tw.len == 0 or tw[0] != '-') break;
                }
            }

            // Unwrap eval '...'
            if (eql(exe, "eval") and tail.len > 0) {
                var joined = std.ArrayList(u8).init(alloc);
                for (tail, 0..) |t, j| {
                    if (j > 0) joined.append(' ') catch break;
                    joined.appendSlice(t.text) catch break;
                }
                if (checkCommands(joined.items, cwd, depth + 1)) |reason| return reason;
            }

            // Update pipeline state for next segment.
            if (is_pipe) {
                if (eql(exe, "pgrep") or eql(exe, "lsof") or eql(exe, "pidof") or eql(exe, "ps")) {
                    pipe_pid_probe = true;
                } else if (pipe_pid_probe and (eql(exe, "grep") or eql(exe, "egrep") or eql(exe, "fgrep") or eql(exe, "rg") or eql(exe, "awk") or eql(exe, "sed") or eql(exe, "cut") or eql(exe, "head") or eql(exe, "tail") or eql(exe, "sort") or eql(exe, "uniq") or eql(exe, "tr"))) {
                    // Preserve pid probe through text filters like `ps aux | grep node | awk '{print $2}' | xargs kill`.
                } else {
                    pipe_pid_probe = false;
                }
            } else {
                pipe_pid_probe = false;
            }
        } else if (!is_pipe) {
            pipe_pid_probe = false;
        }

        seg.clearRetainingCapacity();
    }
    return null;
}

fn evaluateCommand(cmd: S, cwd: S) ?S {
    const trimmed = std.mem.trim(u8, cmd, " \t\r\n");
    if (trimmed.len == 0) return null;
    if (detectSecretLeak(trimmed)) |reason| return reason;
    if (checkCommands(trimmed, cwd, 0)) |reason| return reason;
    return null;
}

fn extractCommandFromObj(obj: V) ?S {
    const keys = [_]S{ "command", "CommandLine", "cmd" };
    for (keys) |k| {
        const val = getObj(obj, k) orelse continue;
        if (val == .string) return val.string;
        if (val == .array) {
            var buf = std.ArrayList(u8).init(alloc);
            for (val.array.items, 0..) |item, idx| {
                if (item != .string) continue;
                if (idx > 0) buf.append(' ') catch return null;
                buf.appendSlice(item.string) catch return null;
            }
            return buf.items;
        }
    }
    return null;
}

fn extractCwd(payload: V, input_obj: V) S {
    if (asStr(getObj(input_obj, "Cwd"))) |c| if (c.len > 0) return c;
    if (asStr(getObj(input_obj, "cwd"))) |c| if (c.len > 0) return c;
    if (asStr(getObj(input_obj, "workdir"))) |c| if (c.len > 0) return c;
    if (asStr(getObj(payload, "cwd"))) |c| if (c.len > 0) return c;
    if (getObj(payload, "workspacePaths")) |wp| {
        if (wp == .array and wp.array.items.len > 0 and wp.array.items[0] == .string) {
            return wp.array.items[0].string;
        }
    }
    return "";
}

fn writeJsonString(writer: anytype, s: S) !void {
    try writer.writeByte('"');
    for (s) |c| {
        switch (c) {
            '"' => try writer.writeAll("\\\""),
            '\\' => try writer.writeAll("\\\\"),
            '\n' => try writer.writeAll("\\n"),
            '\r' => try writer.writeAll("\\r"),
            '\t' => try writer.writeAll("\\t"),
            else => try writer.writeByte(c),
        }
    }
    try writer.writeByte('"');
}

fn run() !u8 {
    var mode: Mode = .claude;
    var arg_it = try std.process.argsWithAllocator(alloc);
    _ = arg_it.next(); // argv[0]
    if (arg_it.next()) |a1| {
        if (eql(a1, "agy") or eql(a1, "antigravity")) {
            mode = .agy;
        } else if (eql(a1, "codex")) {
            mode = .codex;
        } else if (eql(a1, "--version")) {
            try std.io.getStdOut().writeAll("lki-safety-guard 1.0.0\n");
            return 0;
        }
    }

    const raw = std.io.getStdIn().readToEndAlloc(alloc, 4 * 1024 * 1024) catch return 0;
    if (raw.len == 0) return 0;

    const parsed = std.json.parseFromSlice(V, alloc, raw, .{ .duplicate_field_behavior = .use_last }) catch return 0;
    const payload = parsed.value;
    if (payload != .object) return 0;

    var input_obj: V = .null;
    if (getObj(payload, "tool_input")) |ti| {
        if (ti == .object) input_obj = ti;
    }
    if (input_obj == .null) {
        if (getObj(payload, "toolCall")) |tc| {
            if (tc == .object) {
                if (asStr(getObj(tc, "name"))) |tname| {
                    if (!eql(tname, "run_command") and !eql(tname, "Bash") and !eql(tname, "Monitor") and !eql(tname, "shell") and !eql(tname, "exec_command")) {
                        return 0;
                    }
                }
                if (getObj(tc, "args")) |a| {
                    if (a == .object) input_obj = a;
                }
            }
        }
    }
    if (input_obj == .null) return 0;

    const cmd = extractCommandFromObj(input_obj) orelse return 0;
    const cwd = extractCwd(payload, input_obj);

    const denial = evaluateCommand(cmd, cwd) orelse return 0;

    if (mode == .agy) {
        var out = std.ArrayList(u8).init(alloc);
        const w = out.writer();
        try w.writeAll("{\"decision\":\"deny\",\"reason\":");
        try writeJsonString(w, denial);
        try w.writeAll("}\n");
        try std.io.getStdOut().writeAll(out.items);
        return 0;
    } else {
        const stderr = std.io.getStdErr();
        try stderr.writeAll(denial);
        try stderr.writeAll("\n");
        return 2;
    }
}

pub fn main() void {
    defer arena.deinit();
    const code = run() catch 0;
    if (code != 0) std.process.exit(code);
}
