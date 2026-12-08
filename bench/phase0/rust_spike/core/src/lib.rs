#![forbid(unsafe_code)]

#[repr(u32)]
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Gate {
    Unknown = 0,
    Same = 1,
    Different = 2,
    BypassedDifferent = 3,
}

#[repr(u32)]
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Reference {
    Unknown = 0,
    Missing = 1,
    Ambiguous = 2,
    Incompatible = 3,
    ProvenanceChanged = 4,
    Resolved = 5,
}

type Resolution = (Reference, u32);

struct Reader<'a>(&'a [u8]);

impl<'a> Reader<'a> {
    fn new(data: &'a [u8], magic: &[u8; 4]) -> Option<Self> {
        Some(Self(data.strip_prefix(magic)?))
    }

    fn bytes(&mut self, length: usize) -> Option<&'a [u8]> {
        let (header, tail) = self.0.split_at_checked(length)?;
        self.0 = tail;
        Some(header)
    }

    fn byte(&mut self) -> Option<u8> {
        self.bytes(1)?.first().copied()
    }

    fn boolean(&mut self) -> Option<bool> {
        match self.byte()? {
            0 => Some(false),
            1 => Some(true),
            _ => None,
        }
    }

    fn number(&mut self) -> Option<u32> {
        Some(u32::from_le_bytes(self.bytes(4)?.try_into().ok()?))
    }

    fn blob(&mut self) -> Option<&'a [u8]> {
        let length = usize::try_from(self.number()?).ok()?;
        self.bytes(length)
    }

    fn text(&mut self) -> Option<&'a str> {
        let bytes = self.blob()?;
        std::str::from_utf8(bytes).ok().filter(|s| !s.is_empty())
    }

    fn end(&self) -> Option<()> {
        self.0.is_empty().then_some(())
    }
}

#[derive(PartialEq, Eq)]
struct Exact<'a> {
    digest: &'a [u8],
    membership: &'a [u8],
    provenance: &'a str,
    history: &'a str,
}

struct Port<'a> {
    scope: &'a [u8],
    hint: Option<Hint<'a>>,
    exact: Option<Exact<'a>>,
}

struct Hint<'a> {
    topology: &'a [u8],
    bounds: Option<[f64; 6]>,
}

fn hint<'a>(input: &mut Reader<'a>) -> Option<Hint<'a>> {
    let topology = input.bytes(12)?;
    let bounds = if input.boolean()? {
        let mut values = [0.0; 6];
        for value in &mut values {
            *value = f64::from_le_bytes(input.bytes(8)?.try_into().ok()?);
            if !value.is_finite() {
                return None;
            }
        }
        if (0..3).any(|axis| values[axis] > values[axis + 3]) {
            return None;
        }
        Some(values)
    } else {
        None
    };
    Some(Hint { topology, bounds })
}

fn validate_membership(data: &[u8]) -> Option<()> {
    let mut input = Reader(data);
    let mut previous = "";
    for _ in 0..input.number()? {
        let name = input.text()?;
        if name <= previous {
            return None;
        }
        previous = name;
        for _ in 0..input.number()? {
            if input.number()? == 0 || input.byte()? > 3 {
                return None;
            }
        }
    }
    input.end()
}

fn port(data: &[u8]) -> Option<Port<'_>> {
    let mut input = Reader::new(data, b"OPG1")?;
    let scope = input.bytes(32)?;
    let hint = if input.boolean()? { Some(hint(&mut input)?) } else { None };
    let exact = if input.boolean()? {
        let digest = input.bytes(32)?;
        let membership = input.blob()?;
        validate_membership(membership)?;
        Some(Exact { digest, membership, provenance: input.text()?, history: input.text()? })
    } else {
        None
    };
    input.end()?;
    Some(Port { scope, hint, exact })
}

pub fn compare(before: &[u8], after: &[u8]) -> Gate {
    let (Some(left), Some(right)) = (port(before), port(after)) else { return Gate::Unknown };
    if left.scope != right.scope {
        return Gate::Unknown;
    }
    if let (Some(a), Some(b)) = (left.hint, right.hint) {
        let different_bounds = matches!((a.bounds, b.bounds), (Some(a), Some(b)) if a != b);
        if a.topology != b.topology || different_bounds {
            return Gate::BypassedDifferent;
        }
    }
    match (left.exact, right.exact) {
        (Some(a), Some(b)) if a == b => Gate::Same,
        (Some(_), Some(_)) => Gate::Different,
        _ => Gate::Unknown,
    }
}

fn inspect(data: &[u8]) -> Option<Resolution> {
    let mut input = Reader::new(data, b"OPR1")?;
    let kind = input.byte()?;
    if !matches!(kind, 1 | 2) {
        return None;
    }
    let ambiguous = input.boolean()?;
    let captured = if input.boolean()? { Some(input.text()?) } else { None };
    let origins = if input.boolean()? { Some(input.text()?) } else { None };
    let count = input.number()?;
    let mut member = (0, 0);
    for _ in 0..count {
        member = (input.number()?, input.byte()?);
        if member.1 > 3 {
            return None;
        }
    }
    input.end()?;
    let status = match count {
        0 => Reference::Missing,
        _ if count != 1 || ambiguous => Reference::Ambiguous,
        _ if member.1 != kind || member.0 == 0 => Reference::Incompatible,
        _ if captured.is_some() && captured != origins => Reference::ProvenanceChanged,
        _ => return Some((Reference::Resolved, member.0)),
    };
    Some((status, 0))
}

pub fn resolve(data: &[u8]) -> Resolution {
    inspect(data).unwrap_or((Reference::Unknown, 0))
}

fn forward(data: &[u8]) -> Option<Resolution> {
    let mut input = Reader::new(data, b"OPH1")?;
    let kind = input.byte()?;
    if !matches!(kind, 1 | 2) {
        return None;
    }
    let mut ambiguous = input.boolean()?;
    let originals = input.number()?;
    ambiguous |= originals > 1;
    let mut result = 0;
    for _ in 0..input.number()? {
        let member = input.number()?;
        let candidate_kind = input.byte()?;
        let same_role = input.boolean()?;
        if candidate_kind > 3 {
            return None;
        }
        if member > 0 && candidate_kind == kind && same_role {
            ambiguous |= result != 0 && result != member;
            result = member;
        }
    }
    input.end()?;
    if result != 0 && originals == 0 {
        return None;
    }
    Some(match (result, ambiguous) {
        (0, _) => (Reference::Missing, 0),
        (_, true) => (Reference::Ambiguous, 0),
        (_, false) => (Reference::Resolved, result),
    })
}

pub fn follow(data: &[u8]) -> Resolution {
    forward(data).unwrap_or((Reference::Unknown, 0))
}
