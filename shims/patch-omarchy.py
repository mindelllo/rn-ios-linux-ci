#!/usr/bin/env python3
"""Idempotently patch omarchy-apple-dev for React Native / Expo iOS workspaces on Linux."""
import os
import sys
from pathlib import Path


def patch_file(path: Path, old: str, new: str, label: str) -> None:
    if not path.is_file():
        return
    text = path.read_text(encoding="utf-8")
    if new in text:
        return
    if old not in text:
        return
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    print(f"[rn-ios-linux-ci] Patched {label} in {path}")


def main() -> int:
    root = Path(
        sys.argv[1]
        if len(sys.argv) > 1
        else os.environ.get("OMARCHY_APPLE_DEV_DIR", os.path.expanduser("~/.local/share/omarchy-apple-dev"))
    )
    if not root.is_dir():
        return 0

    patch_file(
        root / "cocoapods" / "linux.rb",
        "\n".join([
            "      text = File.read(script)",
            "      next unless text.include?('/usr/bin/codesign')",
            "      File.write(script, text.gsub('/usr/bin/codesign', 'codesign'))",
        ]),
        "\n".join([
            "      text = File.read(script)",
            "      updated = text.sub(/\\A#!\\/bin\\/sh\\b/, '#!/usr/bin/env bash').gsub('/usr/bin/codesign', 'codesign')",
            "      next if updated == text",
            "      File.write(script, updated)",
        ]),
        "rewrite Pods script shebangs to bash",
    )

    patch_file(
        root / "tools" / "xcbuild.py",
        '                L.append(f"build {nesc(stamp)}: step {nesc(st)} || " + " ".join(nesc(x) for x in prev + [c[0] for c in copies if c[0].startswith(b.dd)]))',
        "\n".join([
            "                copy_deps = []",
            "                for c in copies:",
            "                    if not c[0].startswith(b.dd):",
            "                        continue",
            "                    owner = b.product_owner.get(os.path.basename(c[0]))",
            "                    if owner and owner in self.done:",
            "                        copy_deps.append(self.done[owner])",
            "                    elif c[0] in self.products:",
            "                        copy_deps.append(c[0])",
            '                L.append(f"build {nesc(stamp)}: step {nesc(st)} || " + " ".join(nesc(x) for x in prev + copy_deps))',
        ]),
        "PBXCopyFilesBuildPhase bundle dependency resolution",
    )

    patch_file(
        root / "cocoapods" / "linux.rb",
        "    projects = Dir.glob(File.join(dir, '*.xcodeproj')) + Dir.glob(File.join(dir, 'Pods', 'Pods.xcodeproj'))",
        "    projects = (Dir.glob(File.join(dir, '*.xcodeproj')) + Dir.glob(File.join(dir, 'Pods', 'Pods.xcodeproj'))).select { |p| File.exist?(File.join(p, 'project.pbxproj')) }",
        "ignore incomplete .xcodeproj directories",
    )

    prev_allh_block = "\n".join([
        "        allh = {}",
        "        for o in t.proj.targets:",
        "            for ph in o.phases():",
        '                if ph.get("isa") == "PBXHeadersBuildPhase":',
        '                    mod = o.s.get("PRODUCT_MODULE_NAME")',
        "                    for path, st_, _, _ in self.b.phase_files(o, ph):",
        "                        if not path.endswith(HEADER_EXTS):",
        "                            continue",
        '                        attrs = st_.get("ATTRIBUTES", []) if isinstance(st_, dict) else []',
        '                        if "Public" not in attrs and "Private" not in attrs:',
        "                            continue",
        "                        base = os.path.basename(path)",
        '                        key = f"{mod}/{base}"',
        '                        entry = (os.path.dirname(path) + "/", base)',
        "                        prev_entry = allh.get(key)",
        '                        if prev_entry is None or (os.path.basename(os.path.dirname(path)) == mod and os.path.basename(prev_entry[0].rstrip("/")) != mod) or len(entry[0]) < len(prev_entry[0]):',
        "                            allh[key] = entry",
    ])
    prev_allh_with_own = prev_allh_block + "\n" + "\n".join([
        "        for k, v in own.items():",
        "            allh.setdefault(k, v)",
    ])
    prev_allh_export_flat = "\n".join([
        "        allh = {}",
        "        for o in t.proj.targets:",
        '            export_flat = (o is t) or o.s.yes("USE_HEADERMAP", True)',
        "            for ph in o.phases():",
        '                if ph.get("isa") == "PBXHeadersBuildPhase":',
        '                    mod = o.s.get("PRODUCT_MODULE_NAME")',
        "                    for path, _, _, _ in self.b.phase_files(o, ph):",
        "                        if not path.endswith(HEADER_EXTS):",
        "                            continue",
        "                        base = os.path.basename(path)",
        '                        entry = (os.path.dirname(path) + "/", base)',
        '                        key = f"{mod}/{base}"',
        "                        prev_entry = allh.get(key)",
        '                        if prev_entry is None or (os.path.basename(os.path.dirname(path)) == mod and os.path.basename(prev_entry[0].rstrip("/")) != mod) or len(entry[0]) < len(prev_entry[0]):',
        "                            allh[key] = entry",
        "                        if export_flat:",
        "                            prev_flat = allh.get(base)",
        "                            if prev_flat is None or len(entry[0]) < len(prev_flat[0]):",
        "                                allh[base] = entry",
        "        for k, v in own.items():",
        "            allh[k] = v",
    ])
    prev_allh_pub_listdir = "\n".join([
        "        allh = {}",
        "        for o in t.proj.targets:",
        '            mod = o.s.get("PRODUCT_MODULE_NAME")',
        "            for ph in o.phases():",
        '                if ph.get("isa") == "PBXHeadersBuildPhase":',
        "                    for path, st_, _, _ in self.b.phase_files(o, ph):",
        "                        if not path.endswith(HEADER_EXTS):",
        "                            continue",
        '                        attrs = st_.get("ATTRIBUTES", []) if isinstance(st_, dict) else []',
        '                        if "Public" not in attrs and "Private" not in attrs:',
        "                            continue",
        "                        base = os.path.basename(path)",
        '                        key = f"{mod}/{base}"',
        '                        entry = (os.path.dirname(path) + "/", base)',
        "                        prev_entry = allh.get(key)",
        '                        if prev_entry is None or (os.path.basename(os.path.dirname(path)) == mod and os.path.basename(prev_entry[0].rstrip("/")) != mod) or len(entry[0]) < len(prev_entry[0]):',
        "                            allh[key] = entry",
        '            if o.s.yes("DEFINES_MODULE") and o.s.yes("USE_HEADERMAP", True):',
        '                pods_root = o.s.get("PODS_ROOT")',
        '                pub_dir = os.path.join(pods_root, "Headers", "Public", o.name) if pods_root else ""',
        '                if pub_dir and os.path.isdir(pub_dir) and not os.path.exists(os.path.join(pub_dir, "module.modulemap")):',
        "                    for fn in os.listdir(pub_dir):",
        "                        if fn.endswith(HEADER_EXTS) and os.path.isfile(os.path.join(pub_dir, fn)):",
        '                            allh.setdefault(fn, (pub_dir + "/", fn))',
        "                            if mod:",
        '                                allh.setdefault(f"{mod}/{fn}", (pub_dir + "/", fn))',
        "        for k, v in own.items():",
        "            allh[k] = v",
    ])
    prev_allh_pub_walk_defines = "\n".join([
        "        allh = {}",
        "        for o in t.proj.targets:",
        '            mod = o.s.get("PRODUCT_MODULE_NAME")',
        "            for ph in o.phases():",
        '                if ph.get("isa") == "PBXHeadersBuildPhase":',
        "                    for path, st_, _, _ in self.b.phase_files(o, ph):",
        "                        if not path.endswith(HEADER_EXTS):",
        "                            continue",
        '                        attrs = st_.get("ATTRIBUTES", []) if isinstance(st_, dict) else []',
        '                        if "Public" not in attrs and "Private" not in attrs:',
        "                            continue",
        "                        base = os.path.basename(path)",
        '                        key = f"{mod}/{base}"',
        '                        entry = (os.path.dirname(path) + "/", base)',
        "                        prev_entry = allh.get(key)",
        '                        if prev_entry is None or (os.path.basename(os.path.dirname(path)) == mod and os.path.basename(prev_entry[0].rstrip("/")) != mod) or len(entry[0]) < len(prev_entry[0]):',
        "                            allh[key] = entry",
        '            if o.s.yes("DEFINES_MODULE") and o.s.yes("USE_HEADERMAP", True):',
        '                pods_root = o.s.get("PODS_ROOT")',
        '                pub_dir = os.path.join(pods_root, "Headers", "Public", o.name) if pods_root else ""',
        "                if pub_dir and os.path.isdir(pub_dir):",
        "                    for cur_dir, _, fns in os.walk(pub_dir):",
        '                        if "module.modulemap" in fns:',
        "                            continue",
        "                        for fn in fns:",
        '                            if not fn.endswith(HEADER_EXTS) or fn.endswith("-umbrella.h"):',
        "                                continue",
        '                            entry = (cur_dir + "/", fn)',
        "                            prev_flat = allh.get(fn)",
        "                            if prev_flat is None or len(entry[0]) < len(prev_flat[0]):",
        "                                allh[fn] = entry",
        "                            if mod:",
        '                                key = f"{mod}/{fn}"',
        "                                prev_mod = allh.get(key)",
        "                                if prev_mod is None or len(entry[0]) < len(prev_mod[0]):",
        "                                    allh[key] = entry",
        "        for k, v in own.items():",
        "            allh[k] = v",
    ])
    new_allh_block = prev_allh_pub_walk_defines.replace(
        '            if o.s.yes("DEFINES_MODULE") and o.s.yes("USE_HEADERMAP", True):',
        '            if o.s.yes("USE_HEADERMAP", True):',
    )

    for old_allh_block in (
        "\n".join([
            "        allh = {}",
            "        for o in t.proj.targets:",
            "            for ph in o.phases():",
            '                if ph.get("isa") == "PBXHeadersBuildPhase":',
            '                    mod = o.s.get("PRODUCT_MODULE_NAME")',
            "                    for path, _, _, _ in self.b.phase_files(o, ph):",
            "                        if path.endswith(HEADER_EXTS):",
            "                            base = os.path.basename(path)",
            '                            allh.setdefault(base, (os.path.dirname(path) + "/", base))',
            '                            allh.setdefault(f"{mod}/{base}", (os.path.dirname(path) + "/", base))',
        ]),
        "\n".join([
            "        allh = {}",
            "        for o in t.proj.targets:",
            "            for ph in o.phases():",
            '                if ph.get("isa") == "PBXHeadersBuildPhase":',
            '                    mod = o.s.get("PRODUCT_MODULE_NAME")',
            "                    for path, _, _, _ in self.b.phase_files(o, ph):",
            "                        if path.endswith(HEADER_EXTS):",
            "                            base = os.path.basename(path)",
            "                            # Keep all-target-headers.hmap module-qualified only so flat pod headers",
            "                            # (e.g. React-graphics/Float.h, RCT-Folly/Stdlib.h) do not shadow SDK/libc++ <...>.",
            '                            allh.setdefault(f"{mod}/{base}", (os.path.dirname(path) + "/", base))',
        ]),
        prev_allh_block,
        prev_allh_with_own,
        prev_allh_export_flat,
        prev_allh_pub_listdir,
        prev_allh_pub_walk_defines,
    ):
        patch_file(
            root / "tools" / "xcbuild.py",
            old_allh_block,
            new_allh_block,
            "visibility-aware all-target-headers.hmap",
        )

    patch_file(
        root / "tools" / "xcbuild.py",
        "\n".join([
            '        with open(d["script_path"], "w") as f:',
            '            f.write(d["script"])',
        ]),
        "\n".join([
            '        with open(d["script_path"], "w") as f:',
            '            f.write(d["script"].replace("/usr/libexec/PlistBuddy", "PlistBuddy"))',
        ]),
        "PlistBuddy shim lookup in script phases",
    )

    patch_file(
        root / "tools" / "xcbuild.py",
        "\n".join([
            "        link_inputs = []",
            "        phase_i = 0",
            "        for ph in t.phases():",
        ]),
        "\n".join([
            "        link_inputs = []",
            "        phase_i = 0",
            '        info_path = os.path.normpath(os.path.join(s.get("TARGET_BUILD_DIR"), s.get("INFOPLIST_PATH"))) if kind in ("app", "appex", "framework", "bundle") and s.get("INFOPLIST_PATH") else ""',
            "        info_emitted = False",
            "",
            "        def emit_infoplist():",
            "            nonlocal info_emitted",
            "            if info_emitted or not info_path:",
            "                return",
            '            ip = s.get("INFOPLIST_FILE")',
            '            ip = (ip if os.path.isabs(ip) else os.path.join(s.get("SRCROOT"), ip)) if ip else ""',
            '            env_all = {k: s.get(k) for k in s.keys() if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k)}',
            '            for k in ("PRODUCT_BUNDLE_IDENTIFIER", "EXECUTABLE_NAME", "PRODUCT_NAME", "DEVELOPMENT_LANGUAGE", "MARKETING_VERSION",',
            '                      "CURRENT_PROJECT_VERSION", "PRODUCT_BUNDLE_PACKAGE_TYPE", "PRODUCT_MODULE_NAME"):',
            "                env_all.setdefault(k, s.get(k))",
            '            st_ip = self.step(t, "infoplist", {"src": ip, "dst": info_path, "settings": env_all, "product_kind": kind, "sdk": b.sdk,',
            '                                               "platform": b.platform, "sdk_version": b.sdk_version, "min_key": b.dt_key,',
            '                                               "partial": os.path.join(tmp, "assetcatalog_generated_info.plist"),',
            '                                               "pkginfo": os.path.join(s.get("TARGET_BUILD_DIR"), s.get("PKGINFO_PATH")) if kind == "app" else ""})',
            '            L.append(f"build {nesc(info_path)}: step {nesc(st_ip)}" + (" | " + nesc(ip) if ip and os.path.exists(ip) else "") + " || " + " ".join(nesc(x) for x in prev))',
            '            L.append(f"  desc = Info.plist {s.get(\'FULL_PRODUCT_NAME\')}")',
            "            prev.append(info_path)",
            "            info_emitted = True",
            "",
            "        for ph in t.phases():",
        ]),
        "emit_infoplist helper in target()",
    )

    patch_file(
        root / "tools" / "xcbuild.py",
        "\n".join([
            '                outlists = [s.expand(x) for x in ph.get("outputFileListPaths", [])]',
            '                stamp = os.path.join(stamps, f"script-{phase_i}.stamp")',
        ]),
        "\n".join([
            '                outlists = [s.expand(x) for x in ph.get("outputFileListPaths", [])]',
            "                if info_path and any(os.path.normpath(x) == info_path for x in ins):",
            "                    emit_infoplist()",
            '                stamp = os.path.join(stamps, f"script-{phase_i}.stamp")',
        ]),
        "emit Info.plist before script phases that consume it",
    )

    patch_file(
        root / "tools" / "xcbuild.py",
        "\n".join([
            "        # Info.plist and PkgInfo (bundles), then the target is done",
            '        final = os.path.join(stamps, "done.stamp")',
            '        if kind in ("app", "appex", "framework", "bundle"):',
            '            info = os.path.join(s.get("TARGET_BUILD_DIR"), s.get("INFOPLIST_PATH"))',
            '            ip = s.get("INFOPLIST_FILE")',
            '            ip = (ip if os.path.isabs(ip) else os.path.join(s.get("SRCROOT"), ip)) if ip else ""',
            '            env_all = {k: s.get(k) for k in s.keys() if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k)}',
            '            for k in ("PRODUCT_BUNDLE_IDENTIFIER", "EXECUTABLE_NAME", "PRODUCT_NAME", "DEVELOPMENT_LANGUAGE", "MARKETING_VERSION",',
            '                      "CURRENT_PROJECT_VERSION", "PRODUCT_BUNDLE_PACKAGE_TYPE", "PRODUCT_MODULE_NAME"):',
            "                env_all.setdefault(k, s.get(k))",
            '            st = self.step(t, "infoplist", {"src": ip, "dst": info, "settings": env_all, "product_kind": kind, "sdk": b.sdk,',
            '                                            "platform": b.platform, "sdk_version": b.sdk_version, "min_key": b.dt_key,',
            '                                            "partial": os.path.join(tmp, "assetcatalog_generated_info.plist"),',
            '                                            "pkginfo": os.path.join(s.get("TARGET_BUILD_DIR"), s.get("PKGINFO_PATH")) if kind == "app" else ""})',
            '            L.append(f"build {nesc(info)}: step {nesc(st)}" + (" | " + nesc(ip) if ip and os.path.exists(ip) else "") + " || " + " ".join(nesc(x) for x in prev))',
            '            L.append(f"  desc = Info.plist {s.get(\'FULL_PRODUCT_NAME\')}")',
            "            prev.append(info)",
        ]),
        "\n".join([
            "        # Info.plist and PkgInfo (bundles), then the target is done",
            '        final = os.path.join(stamps, "done.stamp")',
            "        emit_infoplist()",
        ]),
        "avoid duplicate Info.plist emission at end of target()",
    )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
