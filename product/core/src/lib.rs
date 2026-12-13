#![forbid(unsafe_code)]
//! Parameter expressions and dimensions for Opus part documents.

use serde::{Deserialize, Serialize};
pub mod publication;
use std::collections::{BTreeMap, BTreeSet};

#[derive(Debug, Clone, PartialEq, Deserialize, Serialize)]
#[serde(untagged)]
pub enum Expression {
    Number(f64),
    Text(String),
}

#[derive(Clone, Copy, PartialEq, Debug, Serialize)]
pub enum Dimension {
    #[serde(rename = "")]
    Scalar,
    #[serde(rename = "length")]
    Length,
    #[serde(rename = "angle")]
    Angle,
}

#[derive(Clone, Copy, Debug, PartialEq, Serialize)]
pub struct Quantity {
    pub value: f64,
    pub unit: Dimension,
}

#[derive(Debug, Serialize)]
pub struct Diagnostic {
    pub code: &'static str,
    pub parameters: BTreeMap<&'static str, String>,
}

impl Diagnostic {
    fn new(code: &'static str) -> Self {
        Self {
            code,
            parameters: BTreeMap::new(),
        }
    }
    fn named(code: &'static str, name: &str) -> Self {
        Self {
            code,
            parameters: BTreeMap::from([("name", name.to_owned())]),
        }
    }
}

fn unit(name: &str) -> Option<Quantity> {
    use Dimension::*;
    let (value, unit) = match name {
        "mm" => (1., Length),
        "cm" => (10., Length),
        "m" => (1000., Length),
        "inch" => (25.4, Length),
        "deg" => (1., Angle),
        _ => return None,
    };
    Some(Quantity { value, unit })
}

impl Quantity {
    fn scalar(value: f64) -> Self {
        Self {
            value,
            unit: Dimension::Scalar,
        }
    }

    fn binary(self, op: char, b: Self) -> Result<Self, Diagnostic> {
        use Dimension::Scalar;
        let a = self;
        let (value, unit) = match op {
            '+' if a.unit == b.unit => (a.value + b.value, a.unit),
            '-' if a.unit == b.unit => (a.value - b.value, a.unit),
            '*' if a.unit == Scalar => (a.value * b.value, b.unit),
            '*' if b.unit == Scalar => (a.value * b.value, a.unit),
            '/' if b.unit == Scalar => (a.value / b.value, a.unit),
            '/' if a.unit == b.unit => (a.value / b.value, Scalar),
            _ => return Err(Diagnostic::new("parameter.dimension")),
        };
        if !value.is_finite() {
            return Err(invalid());
        }
        Ok(Self { value, unit })
    }
}

enum Token {
    Constant(Quantity),
    Name(String),
    Binary(char),
    Negate,
}

fn invalid() -> Diagnostic {
    Diagnostic::new("parameter.expression")
}

struct Parser<'a> {
    rest: &'a str,
    program: Vec<Token>,
}

impl<'a> Parser<'a> {
    fn peek(&mut self) -> Option<char> {
        self.rest = self.rest.trim_start();
        self.rest.chars().next()
    }

    fn word(&mut self) -> &'a str {
        let n = self
            .rest
            .find(|c| !unicode_ident::is_xid_continue(c))
            .unwrap_or(self.rest.len());
        let (word, rest) = self.rest.split_at(n);
        self.rest = rest;
        word
    }

    fn primary(&mut self) -> Result<(), Diagnostic> {
        match self.peek().ok_or_else(invalid)? {
            sign @ ('+' | '-') => {
                self.rest = &self.rest[1..];
                self.primary()?;
                if sign == '-' {
                    self.program.push(Token::Negate);
                }
            }
            '(' => {
                self.rest = &self.rest[1..];
                self.expression(1)?;
                if self.peek() != Some(')') {
                    return Err(invalid());
                }
                self.rest = &self.rest[1..];
            }
            c if c == '_' || unicode_ident::is_xid_start(c) => {
                let name = self.word();
                self.program.push(match unit(name) {
                    Some(q) => Token::Constant(q),
                    None => Token::Name(name.to_owned()),
                });
            }
            '0'..='9' | '.' => {
                let input = self.rest;
                self.rest = self.rest.trim_start_matches(|c: char| c.is_ascii_digit());
                if let Some(after_dot) = self.rest.strip_prefix('.') {
                    self.rest = after_dot.trim_start_matches(|c: char| c.is_ascii_digit());
                }
                if self.rest.starts_with(['e', 'E']) {
                    self.rest = self.rest[1..]
                        .strip_prefix(['+', '-'])
                        .unwrap_or(&self.rest[1..]);
                    self.rest = self.rest.trim_start_matches(|c: char| c.is_ascii_digit());
                }
                let value: f64 = input[..input.len() - self.rest.len()]
                    .parse()
                    .map_err(|_| invalid())?;
                if !value.is_finite() {
                    return Err(invalid());
                }
                let mut q = Quantity::scalar(value);
                if self.peek().is_some_and(unicode_ident::is_xid_start) {
                    q = q.binary('*', unit(self.word()).ok_or_else(invalid)?)?;
                }
                self.program.push(Token::Constant(q));
            }
            _ => return Err(invalid()),
        }
        Ok(())
    }

    fn expression(&mut self, min_precedence: u8) -> Result<(), Diagnostic> {
        self.primary()?;
        while let Some(op) = self.peek() {
            let priority = match op {
                '+' | '-' => 1,
                '*' | '/' => 2,
                _ => break,
            };
            if priority < min_precedence {
                break;
            }
            self.rest = &self.rest[1..];
            self.expression(priority + 1)?;
            self.program.push(Token::Binary(op));
        }
        Ok(())
    }

    fn compile(expr: &Expression) -> Result<Vec<Token>, Diagnostic> {
        match expr {
            Expression::Number(n) if n.is_finite() => {
                Ok(vec![Token::Constant(Quantity::scalar(*n))])
            }
            Expression::Text(src) if src.chars().count() <= 256 => {
                let normalized = src.replace(',', ".");
                let mut parser = Parser {
                    rest: &normalized,
                    program: vec![],
                };
                parser.expression(1)?;
                if parser.peek().is_some() {
                    return Err(invalid());
                }
                Ok(parser.program)
            }
            _ => Err(invalid()),
        }
    }
}

struct Frame<'a> {
    name: &'a str,
    tokens: std::slice::Iter<'a, Token>,
    stack: Vec<Quantity>,
}

/// Evaluate a feature port against an already resolved parameter table.
pub fn resolve(
    expr: &Expression,
    values: &BTreeMap<String, Quantity>,
    wanted: Dimension,
) -> Result<f64, Diagnostic> {
    let mut stack: Vec<Quantity> = Vec::new();
    for token in Parser::compile(expr)? {
        match token {
            Token::Constant(q) => stack.push(q),
            Token::Name(name) => stack.push(
                *values
                    .get(&name)
                    .ok_or_else(|| Diagnostic::named("parameter.unknown", &name))?,
            ),
            Token::Negate => stack.last_mut().ok_or_else(invalid)?.value *= -1.,
            Token::Binary(op) => {
                let b = stack.pop().ok_or_else(invalid)?;
                let a = stack.pop().ok_or_else(invalid)?;
                stack.push(a.binary(op, b)?);
            }
        }
    }
    let q = stack.pop().ok_or_else(invalid)?;
    if q.unit != Dimension::Scalar && q.unit != wanted {
        return Err(Diagnostic::new("parameter.dimension"));
    }
    Ok(q.value)
}

impl std::fmt::Display for Diagnostic {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{} {:?}", self.code, self.parameters)
    }
}
impl std::error::Error for Diagnostic {}

pub fn evaluate(inputs: &[(String, Expression)]) -> Result<BTreeMap<String, Quantity>, Diagnostic> {
    let mut programs = BTreeMap::new();
    for (name, expression) in inputs {
        let mut chars = name.chars();
        if !chars
            .next()
            .is_some_and(|c| c == '_' || unicode_ident::is_xid_start(c))
            || !chars.all(unicode_ident::is_xid_continue)
            || unit(name).is_some()
            || programs.contains_key(name)
        {
            return Err(Diagnostic::named("parameter.name", name));
        }
        programs.insert(name.clone(), Parser::compile(expression)?);
    }
    let frame = |name| -> Result<Frame<'_>, Diagnostic> {
        let (key, tokens) = programs
            .get_key_value(name)
            .ok_or_else(|| Diagnostic::named("parameter.unknown", name))?;
        Ok(Frame {
            name: key,
            tokens: tokens.iter(),
            stack: vec![],
        })
    };
    let mut results = BTreeMap::new();
    let mut active = BTreeSet::new();
    for (name, _) in inputs {
        if results.contains_key(name) {
            continue;
        }
        let mut frames = vec![frame(name)?];
        active.insert(name.as_str());
        while let Some(current) = frames.last_mut() {
            match current.tokens.next() {
                Some(Token::Constant(q)) => current.stack.push(*q),
                Some(Token::Name(dep)) => {
                    if let Some(q) = results.get(dep) {
                        current.stack.push(*q);
                    } else if active.insert(dep) {
                        frames.push(frame(dep)?);
                    } else {
                        return Err(Diagnostic::named("parameter.cycle", dep));
                    }
                }
                Some(Token::Negate) => current.stack.last_mut().ok_or_else(invalid)?.value *= -1.,
                Some(Token::Binary(op)) => {
                    let b = current.stack.pop().ok_or_else(invalid)?;
                    let a = current.stack.pop().ok_or_else(invalid)?;
                    current.stack.push(a.binary(*op, b)?);
                }
                None => {
                    let q = current.stack.pop().ok_or_else(invalid)?;
                    active.remove(current.name);
                    results.insert(current.name.to_owned(), q);
                    frames.pop();
                    if let Some(parent) = frames.last_mut() {
                        parent.stack.push(q);
                    }
                }
            }
        }
    }
    Ok(results)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn resolves_forward_names_and_bound_unit_suffixes() {
        let q = evaluate(&[
            (
                "a".into(),
                Expression::Text("-(2 * w - 1e1cm) / 2 mm".into()),
            ),
            ("w".into(), Expression::Text("1,5 cm".into())),
        ])
        .unwrap();
        assert_eq!(q["a"].value, 35.);
        assert_eq!(q["a"].unit, Dimension::Scalar);
    }
    #[test]
    fn rejects_invalid_expressions() {
        for expr in ["1/0", "1e", "1 +", "(2", "1 inch / 1 deg", "3 4", "1e309"] {
            assert!(evaluate(&[("a".into(), Expression::Text(expr.into()))]).is_err());
        }
    }
}
