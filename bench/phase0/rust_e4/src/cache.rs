#[derive(PartialEq, Eq)]
pub struct Evidence<'a> {
    pub route: &'a str,
    pub scope: &'a str,
    pub body: &'a str,
    pub references: &'a str,
    pub ancestry: &'a str,
}

fn digest(value: &str) -> bool {
    value.len() == 64 && value.bytes().all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
}

impl Evidence<'_> {
    pub fn comparable(&self) -> bool {
        !self.route.is_empty() && !self.scope.is_empty()
            && [self.body, self.references, self.ancestry].into_iter().all(digest)
    }

    pub fn same(&self, other: &Self) -> bool {
        self.comparable() && other.comparable() && self == other
    }
}

pub struct ExactCache<'a, T> {
    pub key: Evidence<'a>,
    pub value: T,
}

impl<T> ExactCache<'_, T> {
    pub fn get(&self, key: &Evidence<'_>) -> Option<&T> {
        self.key.same(key).then_some(&self.value)
    }
}
