"""根据 PEP 440 约束的边界寻找交集中的版本，不查询网络上的发行列表。"""

from packaging.version import InvalidVersion, Version


def specs_compatible(spec_sets):
    if not spec_sets:
        return True
    combined = spec_sets[0]
    for spec in spec_sets[1:]:
        combined &= spec
    if not combined:
        return True

    # 固定版本必须逐项满足全部要求（包括本地版本及任意字符串 ===）。
    pins = [s.version for s in combined
            if s.operator in ("==", "===") and not s.version.endswith(".*")]
    if pins:
        for pin in pins:
            try:
                if combined.contains(pin, prereleases=True):
                    return True
            except InvalidVersion:
                pass
        return False

    boundaries = []
    for spec in combined:
        try:
            boundaries.append(Version(spec.version.removesuffix(".*")))
        except InvalidVersion:
            return False

    # 仅取固定的“常见版本”会漏掉窄区间和 epoch。每个实际边界、
    # 发布段前缀及其后继均参与检查，额外一段覆盖任意精度的开区间。
    depth = max(len(v.release) for v in boundaries) + 1
    releases = {(0, (0,)), (max(v.epoch for v in boundaries) + 1, (0,))}
    candidates = set(boundaries)
    for v in boundaries:
        for size in range(1, len(v.release) + 1):
            prefix = v.release[:size]
            releases.add((v.epoch, prefix))
            releases.add((v.epoch, prefix[:-1] + (prefix[-1] + 1,)))
        padded = v.release + (0,) * (depth - len(v.release))
        releases.add((v.epoch, padded[:-1] + (1,)))

        public = v.public
        if v.dev is not None:
            stem = public.rsplit('.dev', 1)[0]
            candidates.update(Version(stem + f'.dev{n}')
                              for n in (max(0, v.dev - 1), v.dev + 1))
            candidates.add(Version(stem))
        if v.post is not None:
            stem = public.split('.post', 1)[0]
            for n in (max(0, v.post - 1), v.post, v.post + 1):
                candidates.add(Version(stem + f'.post{n}'))
                candidates.add(Version(stem + f'.post{n}.dev0'))
        if v.pre:
            tag, number = v.pre
            stem = (f'{v.epoch}!' if v.epoch else '') + '.'.join(map(str, v.release))
            for n in (max(0, number - 1), number, number + 1):
                for suffix in ('', '.dev0', '.post0'):
                    candidates.add(Version(stem + f'{tag}{n}' + suffix))

    for epoch, release in releases:
        stem = (f'{epoch}!' if epoch else '') + '.'.join(map(str, release))
        for suffix in ('', '.dev0', 'a0', 'b0', 'rc0', '.post0', '.post1'):
            candidates.add(Version(stem + suffix))
    return any(combined.contains(v, prereleases=True) for v in candidates)
