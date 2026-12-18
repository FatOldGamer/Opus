//! Delta v1. A local index is only an address in one output. A retained
//! member inherits its kind from the specified predecessor, never its position.
//! Deletion, modification and generation remain independent properties.
use super::KernelError;
use opus_occt_sys::part::{Change, Member, Topology};

pub(super) const TAG: u8 = 0xd1;
const MAX: usize = (1 << 30) / size_of::<usize>();
const COMPLEX: usize = 2;
const RUN: usize = 3;
const FIRST: usize = 4;
const WINDOW: usize = 12;
const LITERAL: usize = usize::MAX;

fn put(dst: &mut Vec<u8>, mut v: usize) {
    while v >= 128 {
        dst.push(v as u8 | 128);
        v >>= 7;
    }
    dst.push(v as u8);
}

fn simple(index: usize, target: usize, orientation: usize) -> usize {
    let distance = target.abs_diff(index);
    FIRST + ((2 * distance - usize::from(target < index)) << 2) + orientation
}

// Only repeat simple histories. A displacement is relative to each
// individual source index, including inside the repeated sequence.
fn emit(out: &mut Vec<u8>, codes: &[usize]) {
    let mut i = 0;
    while i < codes.len() {
        let mut found = false;
        for back in 1..=i.min(WINDOW) {
            if codes[i - back] != codes[i] {
                continue;
            }
            let mut j = i + 1;
            while j < codes.len() && codes[j] == codes[j - back] {
                j += 1
            }
            if j - i >= 4 {
                put(out, RUN);
                put(out, back);
                put(out, j - i);
                i = j;
                found = true;
                break;
            }
        }
        if !found {
            put(out, codes[i]);
            i += 1;
        }
    }
}

struct Words<'a>(&'a [u8]);
impl Words<'_> {
    fn take(&mut self) -> Option<usize> {
        let (part, rest) = self.0.split_first_chunk::<{ size_of::<usize>() }>()?;
        self.0 = rest;
        Some(usize::from_ne_bytes(*part))
    }
    fn targets(&mut self, count: usize, out: &mut Vec<u8>, n: usize) -> Option<()> {
        put(out, count);
        for _ in 0..count {
            let target = self.take()?;
            let dir = self.take()?;
            if target == 0 || target > n || dir > 3 {
                return None;
            }
            put(out, (target << 2) | dir);
        }
        Some(())
    }
}

/// Read the native operator stream once, without building a second full
/// Topology in the sending process. Reference results have already been
/// resolved to output indices by the native history collector.
pub(super) fn encode(base: u64, words: &[u8]) -> Option<Vec<u8>> {
    let mut src = Words(words);
    let n = src.take()?;
    if base == 0 || n == 0 || n > MAX {
        return None;
    }
    let mut inserted = Vec::with_capacity(n.min(words.len() / size_of::<usize>()));
    for _ in 0..n {
        let kind = src.take()?;
        if kind > 7 {
            return None;
        }
        inserted.push(kind as u8);
    }
    if src.take()? != 0 {
        return None;
    }
    let count = src.take()?;
    if count == 0 || count > src.0.len() / size_of::<usize>() / 5 {
        return None;
    }
    let mut out = Vec::with_capacity(128);
    out.push(TAG);
    out.extend_from_slice(&base.to_le_bytes());
    put(&mut out, n);
    put(&mut out, count);
    let mut codes = Vec::with_capacity(count);
    for i in 1..=count {
        let deleted = src.take()?;
        let target = src.take()?;
        let dir = src.take()?;
        let modified = src.take()?;
        if deleted > 1 || dir > 3 || target > n || (target == 0 && dir != 0) {
            return None;
        }
        if target != 0 {
            inserted[target - 1] = u8::MAX;
        }
        let generated = if modified == 0 { src.take()? } else { 0 };
        if modified == 0 && generated == 0 && (deleted == 0 || target == 0) {
            codes.push(if target == 0 {
                deleted
            } else {
                simple(i, target, dir)
            });
            continue;
        }
        emit(&mut out, &codes);
        codes.clear();
        put(&mut out, COMPLEX);
        put(&mut out, deleted);
        put(&mut out, (target << 2) | dir);
        src.targets(modified, &mut out, n)?;
        let generated = if modified == 0 {
            generated
        } else {
            src.take()?
        };
        src.targets(generated, &mut out, n)?;
    }
    if !src.0.is_empty() {
        return None;
    }
    emit(&mut out, &codes);
    // Only the members that cannot inherit a type require a kind on the wire.
    let mut last = None;
    let mut count = 0;
    for kind in inserted.into_iter().filter(|v| *v != u8::MAX) {
        if last != Some(kind) || count == 128 {
            if let Some(k) = last {
                put(&mut out, ((count - 1) << 3) + usize::from(k))
            }
            last = Some(kind);
            count = 0;
        }
        count += 1;
    }
    if let Some(k) = last {
        put(&mut out, ((count - 1) << 3) + usize::from(k))
    }
    Some(out)
}

struct Reader<'a>(&'a [u8]);
impl Reader<'_> {
    fn read(&mut self) -> Option<usize> {
        let mut x = 0;
        for shift in (0..35).step_by(7) {
            let (b, rest) = self.0.split_first()?;
            self.0 = rest;
            x |= usize::from(b & 127) << shift;
            if *b < 128 {
                return (shift == 0 || *b != 0).then_some(x);
            }
        }
        None
    }
    fn list(&mut self, n: usize) -> Option<Vec<Member>> {
        let count = self.read()?;
        if count > self.0.len() || count > MAX / 2 {
            return None;
        }
        let mut v = Vec::new();
        v.try_reserve_exact(count).ok()?;
        for _ in 0..count {
            let m = self.read()?;
            if m >> 2 == 0 || m >> 2 > n {
                return None;
            }
            v.push([m >> 2, m & 3]);
        }
        Some(v)
    }
}

fn from_simple(code: usize, i: usize) -> Option<Change> {
    let mut c = Change::default();
    match code {
        0 => {}
        1 => c.deleted = true,
        COMPLEX | RUN | LITERAL => return None,
        _ => {
            let z = (code - FIRST) >> 2;
            let target = if z & 1 == 0 {
                i.checked_add(z / 2)?
            } else {
                i.checked_sub(z.div_ceil(2))?
            };
            if target == 0 {
                return None;
            }
            c.retained = Some([target, code & 3]);
        }
    }
    Some(c)
}

fn apply(base: u64, prior: &[usize], input: &[u8]) -> Option<Topology> {
    let (&tag, rest) = input.split_first()?;
    let (b, rest) = rest.split_first_chunk::<8>()?;
    if tag != TAG || base == 0 || u64::from_le_bytes(*b) != base {
        return None;
    }
    let mut r = Reader(rest);
    let n = r.read()?;
    let count = r.read()?;
    if n == 0 || n > MAX || count == 0 || prior.len() != count + 1 || n > count + 128 * r.0.len() {
        return None;
    }
    let mut kinds = Vec::new();
    kinds.try_reserve_exact(n + 1).ok()?;
    kinds.resize(n + 1, usize::MAX);
    let mut history = Vec::new();
    history.try_reserve_exact(count + 1).ok()?;
    history.push(Change::default());
    let mut ring = [LITERAL; WINDOW];
    let (mut back, mut repeat) = (0, 0);
    for (i, &kind) in prior.iter().enumerate().skip(1) {
        let mut code = 0;
        if repeat == 0 {
            code = r.read()?;
            if code == RUN {
                back = r.read()?;
                repeat = r.read()?;
                if !(1..=WINDOW).contains(&back)
                    || back >= i
                    || repeat < 4
                    || repeat > count + 1 - i
                {
                    return None;
                }
            }
        }
        if repeat != 0 {
            code = ring[(i - back) % WINDOW];
            if code == LITERAL {
                return None;
            }
            repeat -= 1;
        }
        let c = if code == COMPLEX {
            let d = r.read()?;
            let m = r.read()?;
            if d > 1 || (m != 0 && m < 4) {
                return None;
            }
            ring[i % WINDOW] = LITERAL;
            Change {
                deleted: d == 1,
                retained: (m != 0).then_some([m >> 2, m & 3]),
                modified: r.list(n)?,
                generated: r.list(n)?,
            }
        } else {
            ring[i % WINDOW] = code;
            from_simple(code, i)?
        };
        if let Some([target, _]) = c.retained {
            let dest = kinds.get_mut(target)?;
            if kind > 7 || (*dest != usize::MAX && *dest != kind) {
                return None;
            }
            *dest = kind;
        }
        history.push(c);
    }
    let (mut remaining, mut fresh) = (0, 0);
    for k in kinds.iter_mut().skip(1) {
        if *k == usize::MAX {
            if remaining == 0 {
                let run = r.read()?;
                if run >= 1024 {
                    return None;
                }
                remaining = (run >> 3) + 1;
                fresh = run & 7;
            }
            *k = fresh;
            remaining -= 1;
        }
    }
    if remaining != 0 || !r.0.is_empty() {
        return None;
    }
    Some(Topology {
        kinds,
        history,
        ends: Vec::new(),
        walls: Vec::new(),
    })
}

pub(super) fn decode(base: u64, prior: &[usize], input: &[u8]) -> Result<Topology, KernelError> {
    apply(base, prior, input).ok_or(KernelError::WorkerProtocol)
}

#[cfg(test)]
mod tests {
    use super::*;
    use opus_occt_sys::part::Shape;

    fn verify(prior: &Shape, child: &Shape) {
        let original = child.topology().unwrap();
        let data = child.topology_bytes().unwrap();
        let wire = encode(73, &data).unwrap();
        let base = prior.topology().unwrap().kinds;
        let actual = decode(73, &base, &wire).unwrap();
        assert_eq!(actual, original);
        assert!(wire.len() < data.len());
        assert!(decode(72, &base, &wire).is_err());
        assert!(decode(73, &base[..base.len() - 1], &wire).is_err());
        for len in 0..wire.len() {
            assert!(decode(73, &base, &wire[..len]).is_err());
        }
        let mut bad = wire;
        bad.push(0);
        assert!(decode(73, &base, &bad).is_err());
    }

    #[test]
    fn exact_history_for_splits_blind_holes_finishes_and_isolated_cuts() {
        let _lease = crate::WorkerContext::enter().unwrap();
        let plate =
            Shape::sweep(&[[0., 0.], [48., 0.], [48., 24.], [0., 24.]], 10., false).unwrap();
        let edge = plate.topology().unwrap().ends[2][1].unwrap();
        for derived in [
            plate.bisect(12.).unwrap(),
            plate.holes(&[[10., 0.]], 4., None).unwrap(),
            plate.holes(&[[10., 8.]], 4., Some(6.)).unwrap(),
            plate.finish(1., false, edge).unwrap(),
            plate.finish(1., true, edge).unwrap(),
        ] {
            verify(&plate, &derived);
        }
        let mut current = plate;
        for i in [3, 0, 6, 9, 2, 11, 7, 5, 4, 10, 8, 1] {
            let next = current
                .holes(
                    &[[4. + 8. * f64::from(i % 6), 6. + 12. * f64::from(i / 6)]],
                    4.,
                    None,
                )
                .unwrap();
            verify(&current, &next);
            current = next;
        }
    }

    #[test]
    fn each_reordered_hole_matches_every_member_and_history_entry() {
        let _lease = crate::WorkerContext::enter().unwrap();
        let mut current =
            Shape::sweep(&[[0., 0.], [180., 0.], [180., 120.], [0., 120.]], 5., false).unwrap();
        for index in 0..150 {
            let at = index * 43 % 150;
            let center = [6. + 11. * f64::from(at % 15), 6. + 11. * f64::from(at / 15)];
            let next = current.holes(&[center], 2., None).unwrap();
            let bytes = next.topology_bytes().unwrap();
            let wire = encode(19, &bytes).unwrap();
            let decoded = decode(19, &current.topology().unwrap().kinds, &wire).unwrap();
            assert_eq!(decoded, next.topology().unwrap(), "hole {index}");
            current = next;
        }
    }

    #[test]
    fn reject_invalid_base_bad_runs_and_impossible_targets() {
        let parent = [usize::MAX, 6];
        let mut prefix = vec![TAG];
        prefix.extend_from_slice(&7u64.to_le_bytes());
        for payload in [
            &[1, 1, 3, 1, 4][..],
            &[1, 1, 4 + 8],
            &[1, 1, 0, 8],
            &[1, 1, 2, 0, 1, 0, 0],
            &[1, 1, 2, 0, 0, 1, 8, 0],
            &[1, 1, 2, 0, 0, 0, 1, 0],
            &[129, 0, 1, 4],
            &[255, 255, 255, 255, 255, 1, 1, 4],
            &[1, 1, 2, 2, 0, 0, 0],
        ] {
            let mut wire = prefix.clone();
            wire.extend_from_slice(payload);
            assert!(decode(7, &parent, &wire).is_err(), "{payload:?}");
        }
    }

    #[test]
    fn long_sequence_preserves_relocated_indices_and_orientations() {
        let n = 65_540usize;
        let mut words = vec![n];
        words.resize(n + 1, 6);
        words.extend([0, n]);
        for i in 1..=n {
            words.extend([0, if i == n { 1 } else { i + 1 }, i % 4, 0, 0]);
        }
        let raw: Vec<u8> = words.into_iter().flat_map(usize::to_ne_bytes).collect();
        let wire = encode(u64::MAX, &raw).unwrap();
        let topo = opus_occt_sys::part::decode_topology(&raw).unwrap();
        assert_eq!(decode(u64::MAX, &topo.kinds, &wire).unwrap(), topo);
        assert!(wire.len() < 100);
    }
}
