// NOT NULL proofs from scan conditions and from arithmetic over proven operands.
//
// The plan the checker sees is not the plan that runs, so a fact is only taken when it follows from what the
// statement means: a condition on a scan of one relation, passed up through nodes that cannot add a NULL. A
// plan that drops or moves such a condition only loses a proof.
//
// A printed column name need not be the column's own: `FROM t AS a(x, y)`, in the statement, a view or an
// inlined function, renames by position and the plan prints the new names. A condition and an output that print
// the same name still mean the same column, but the catalog entry of that name may describe another one. So a
// catalog NOT NULL is only used when it holds for every column the name could stand for.

use std::collections::{HashMap, HashSet};

use serde_json::Value;

use super::computed::{
    is_marked, is_not_null, is_number, is_string_constant, matching_close, skip_quoted,
    strip_parens,
};
use super::{
    Marked, Origin, any_node, carries_set_operation, children, is_plain_ident, mark_joins,
    mark_set_operations, str_key,
};

pub const COMPARISON_OPERATORS: [&str; 6] = ["=", "<>", "<", "<=", ">", ">="];
pub const ARITHMETIC_OPERATORS: [&str; 5] = ["+", "-", "*", "/", "%"];

const SCANS: [&str; 7] = [
    "Seq Scan",
    "Sample Scan",
    "Index Scan",
    "Index Only Scan",
    "Bitmap Heap Scan",
    "Tid Scan",
    "Tid Range Scan",
];

// each emits only rows built from rows of its one `Outer` child, so what held there still holds
const CARRIERS: [&str; 12] = [
    "Sort",
    "Incremental Sort",
    "Limit",
    "Unique",
    "Materialize",
    "Gather",
    "Gather Merge",
    "Memoize",
    "Hash",
    "WindowAgg",
    "Result",
    "Group",
];

const JOINS: [&str; 3] = ["Nested Loop", "Hash Join", "Merge Join"];

// every condition here holds for each row a scan emits
const CONDITIONS: [&str; 3] = ["Filter", "Index Cond", "Recheck Cond"];

const NUMERIC_TYPES: [&str; 6] = [
    "smallint",
    "integer",
    "bigint",
    "numeric",
    "real",
    "double precision",
];

/// What the catalog says about one column of a scanned relation.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct Column {
    /// The column is NOT NULL, and so is every column of the relation that arithmetic could turn into a number.
    pub not_null: bool,
    pub numeric: bool,
    /// The relation is a partition or an inheritance child.
    pub inherits: bool,
}

/// The catalog facts a proof rests on. Anything that is missing proves nothing.
#[derive(Debug, Clone, Default)]
pub struct Catalog {
    // only relations without row level security, whose policies would put conditions in the plan
    pub columns: HashMap<Origin, Column>,
    // the comparison operators for which every operator of that name is strict
    pub strict: HashSet<String>,
    // the arithmetic operators that only `pg_catalog` defines for numbers
    pub arithmetic: HashSet<String>,
    // the arithmetic operators that only `pg_catalog` defines at all, for an operation whose type is not known
    pub nested: HashSet<String>,
    // no user-defined function casts to a number
    pub casts: bool,
    // no user-defined function shadows a whitelisted name
    pub functions: bool,
}

/// Per top-level column proofs.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Proofs {
    // the column is a base column that a scan condition rejects NULL for
    pub filtered: Vec<bool>,
    // the column is arithmetic over operands that are never NULL
    pub arithmetic: Vec<bool>,
}

impl Proofs {
    fn none(column_count: usize) -> Self {
        Self {
            filtered: vec![false; column_count],
            arithmetic: vec![false; column_count],
        }
    }
}

fn root(plan: &Value) -> Option<&Value> {
    plan.get(0)?.get("Plan")
}

/// Whether the plan writes: a `RETURNING` row can differ from the row a scan condition saw.
#[must_use]
pub fn modifies(plan: &Value) -> bool {
    root(plan).is_some_and(|node| {
        any_node(node, &|node| {
            str_key(node, "Node Type") == Some("ModifyTable")
        })
    })
}

/// The relations the plan inserts into or updates. A view is one of them only when an `INSTEAD OF` trigger writes
/// it, because the rewriter replaces any other view with its base table.
#[must_use]
pub fn written_relations(plan: &Value) -> Vec<(String, String)> {
    fn collect(node: &Value, found: &mut Vec<(String, String)>) {
        if str_key(node, "Node Type") == Some("ModifyTable")
            // a delete returns the row it read, whatever the trigger does
            && str_key(node, "Operation") != Some("Delete")
            && let (Some(schema), Some(relation)) =
                (str_key(node, "Schema"), str_key(node, "Relation Name"))
        {
            found.push((schema.to_owned(), relation.to_owned()));
        }
        for child in children(node) {
            collect(child, found);
        }
    }
    let mut found = Vec::new();
    if let Some(node) = root(plan) {
        collect(node, &mut found);
    }
    found
}

fn is_scan(node: &Value) -> bool {
    str_key(node, "Node Type").is_some_and(|kind| SCANS.contains(&kind))
}

fn collect_relations(node: &Value, found: &mut Vec<(String, String)>) {
    if is_scan(node)
        && let (Some(schema), Some(relation)) =
            (str_key(node, "Schema"), str_key(node, "Relation Name"))
    {
        found.push((schema.to_owned(), relation.to_owned()));
    }
    for child in children(node) {
        collect_relations(child, found);
    }
}

/// The relations to look up, empty when nothing in the plan could give a proof.
#[must_use]
pub fn scanned_relations(plan: &Value) -> Vec<(String, String)> {
    let Some(node) = root(plan) else {
        return Vec::new();
    };
    let conditions = any_node(node, &|node| {
        is_scan(node) && CONDITIONS.iter().any(|key| node.get(key).is_some())
    });
    let expressions = super::outputs(node).any(|expr| expr.starts_with('('));
    if !conditions && !expressions {
        return Vec::new();
    }
    let mut found = Vec::new();
    collect_relations(node, &mut found);
    found.sort();
    found.dedup();
    found
}

// splits at spaces that are outside brackets and quotes
fn tokens(text: &str) -> Option<Vec<(usize, &str)>> {
    let bytes = text.as_bytes();
    let mut found = Vec::new();
    let mut depth = 0usize;
    let mut start = 0;
    let mut index = 0;
    while let Some(&byte) = bytes.get(index) {
        match byte {
            b'\'' | b'"' => index = skip_quoted(bytes, index)?,
            b'(' | b'[' => depth += 1,
            b')' | b']' => depth = depth.checked_sub(1)?,
            b' ' if depth == 0 => {
                found.push((start, text.get(start..index)?));
                start = index + 1;
            }
            _ => {}
        }
        index += 1;
    }
    found.push((start, text.get(start..)?));
    Some(found)
}

// whether an arithmetic or comparison operator stands outside every bracket and quote
pub(super) fn has_operator(text: &str) -> bool {
    tokens(text).is_some_and(|tokens| {
        tokens.iter().any(|(_, token)| {
            ARITHMETIC_OPERATORS.contains(token) || COMPARISON_OPERATORS.contains(token)
        })
    })
}

// the inside of `(...)` when the first bracket closes at the very end
fn unwrap_parens(text: &str) -> Option<&str> {
    (text.starts_with('(') && matching_close(text, 0)? + 1 == text.len())
        .then(|| text.get(1..text.len() - 1))
        .flatten()
}

// `left op right`, when exactly one top-level token is one of `operators`
fn split_operator<'a>(text: &'a str, operators: &[&str]) -> Option<(&'a str, &'a str, &'a str)> {
    let tokens = tokens(text)?;
    let mut matches = tokens.iter().filter(|(_, token)| operators.contains(token));
    let (at, operator) = *matches.next()?;
    if matches.next().is_some() {
        return None;
    }
    let left = text.get(..at.checked_sub(1)?)?;
    let right = text.get(at + operator.len() + 1..)?;
    Some((left, operator, right))
}

// the conjuncts of a condition; `AND` only appears at the top of its own parentheses
fn conjuncts<'a>(condition: &'a str, found: &mut Vec<&'a str>) {
    let Some(inner) = unwrap_parens(condition) else {
        return;
    };
    let Some(tokens) = tokens(inner) else {
        return;
    };
    let cuts: Vec<usize> = tokens
        .iter()
        .filter(|(_, token)| *token == "AND")
        .map(|(at, _)| *at)
        .collect();
    if cuts.is_empty() {
        found.push(inner);
        return;
    }
    let mut start = 0;
    for at in cuts {
        conjuncts(inner.get(start..at).unwrap_or_default().trim(), found);
        start = at + "AND".len();
    }
    conjuncts(inner.get(start..).unwrap_or_default().trim(), found);
}

// a value that does not come from another row, so the condition reads the same under any join order
fn is_fixed_value(text: &str) -> bool {
    is_number(text)
        || is_string_constant(text)
        || matches!(text, "true" | "false")
        || text
            .strip_prefix('$')
            .is_some_and(|n| !n.is_empty() && n.bytes().all(|b| b.is_ascii_digit()))
}

fn own_column(text: &str, alias: &str) -> bool {
    text.strip_prefix(alias)
        .and_then(|rest| rest.strip_prefix('.'))
        .is_some_and(is_plain_ident)
}

// the `alias.column` a conjunct proves non-NULL
fn proven_by<'a>(conjunct: &'a str, alias: &str, catalog: &Catalog) -> Option<&'a str> {
    if let Some(column) = conjunct.strip_suffix(" IS NOT NULL") {
        return own_column(column, alias).then_some(column);
    }
    let (left, operator, right) = split_operator(conjunct, &COMPARISON_OPERATORS)?;
    if !catalog.strict.contains(operator) {
        return None;
    }
    if own_column(left, alias) && is_fixed_value(right) {
        Some(left)
    } else {
        (own_column(right, alias) && is_fixed_value(left)).then_some(right)
    }
}

struct Context<'a> {
    catalog: &'a Catalog,
    // whether scan conditions count
    conditions: bool,
}

fn scan_facts(node: &Value, context: &Context) -> HashSet<String> {
    let mut facts = HashSet::new();
    let (Some(schema), Some(relation), Some(alias)) = (
        str_key(node, "Schema"),
        str_key(node, "Relation Name"),
        str_key(node, "Alias"),
    ) else {
        return facts;
    };
    if !is_plain_ident(alias) {
        return facts;
    }
    let mut known = false;
    for (origin, column) in &context.catalog.columns {
        if origin.schema == schema && origin.relation == relation {
            known = true;
            if column.not_null {
                facts.insert(format!("{alias}.{}", origin.column));
            }
        }
    }
    // a relation the catalog does not vouch for may carry conditions the statement does not have
    if known && context.conditions {
        let mut found = Vec::new();
        for key in CONDITIONS {
            if let Some(condition) = str_key(node, key) {
                conjuncts(condition, &mut found);
            }
        }
        facts.extend(
            found
                .into_iter()
                .filter_map(|conjunct| proven_by(conjunct, alias, context.catalog))
                .map(str::to_owned),
        );
    }
    facts
}

fn child<'a>(node: &'a Value, relationship: &str) -> Option<&'a Value> {
    let mut found =
        children(node).filter(|child| str_key(child, "Parent Relationship") == Some(relationship));
    let first = found.next()?;
    found.next().is_none().then_some(first)
}

// the `alias.column`s that are non-NULL in every row `node` emits
fn facts(node: &Value, context: &Context) -> HashSet<String> {
    let Some(kind) = str_key(node, "Node Type") else {
        return HashSet::new();
    };
    let of = |relationship: &str| {
        child(node, relationship).map_or_else(HashSet::new, |child| facts(child, context))
    };
    if SCANS.contains(&kind) {
        scan_facts(node, context)
    } else if CARRIERS.contains(&kind)
        || (kind == "Aggregate" && node.get("Grouping Sets").is_none())
    {
        of("Outer")
    } else if JOINS.contains(&kind) {
        match str_key(node, "Join Type") {
            Some("Inner") => {
                let mut both = of("Outer");
                both.extend(of("Inner"));
                both
            }
            Some("Left" | "Semi" | "Anti") => of("Outer"),
            Some("Right" | "Right Semi" | "Right Anti") => of("Inner"),
            _ => HashSet::new(),
        }
    } else {
        HashSet::new()
    }
}

fn collect_aliases<'a>(node: &'a Value, found: &mut Vec<(&'a str, &'a Value)>) {
    if let Some(alias) = str_key(node, "Alias") {
        found.push((alias, node));
    }
    for child in children(node) {
        collect_aliases(child, found);
    }
}

struct Arithmetic<'a> {
    catalog: &'a Catalog,
    facts: &'a HashSet<String>,
    marked: &'a Marked,
    // EXPLAIN prints output columns without a prefix when the statement has a single relation
    only: Option<(&'a str, &'a Value)>,
    aliases: &'a [(&'a str, &'a Value)],
}

impl Arithmetic<'_> {
    // `alias.column` for an output expression that names a column
    fn qualified(&self, text: &str) -> Option<String> {
        if let Some((alias, column)) = text.split_once('.') {
            return (is_plain_ident(alias) && is_plain_ident(column)).then(|| text.to_owned());
        }
        let (alias, _) = self.only?;
        (is_plain_ident(alias) && is_plain_ident(text)).then(|| format!("{alias}.{text}"))
    }

    fn numeric_column(&self, text: &str) -> bool {
        let Some(qualified) = self.qualified(text) else {
            return false;
        };
        let Some((alias, column)) = qualified.split_once('.') else {
            return false;
        };
        let Some((_, node)) = self.aliases.iter().find(|(name, _)| *name == alias) else {
            return false;
        };
        let (Some(schema), Some(relation)) =
            (str_key(node, "Schema"), str_key(node, "Relation Name"))
        else {
            return false;
        };
        let origin = Origin {
            schema: schema.to_owned(),
            relation: relation.to_owned(),
            column: column.to_owned(),
        };
        self.facts.contains(&qualified)
            && self.catalog.columns.get(&origin).is_some_and(|c| c.numeric)
    }

    fn operation(&self, text: &str, trusted: &HashSet<String>) -> bool {
        split_operator(text, &ARITHMETIC_OPERATORS).is_some_and(|(left, operator, right)| {
            trusted.contains(operator) && self.operand(left) && self.operand(right)
        })
    }

    // a column, a call or an operation: anything but a constant
    fn expression(&self, text: &str) -> bool {
        if is_marked(text, strip_parens(text), self.marked) {
            return false;
        }
        if let Some(inner) = unwrap_parens(text) {
            return self.expression(inner);
        }
        // a cast of a computed number returns NULL only for NULL. A cast of a column is refused, because the
        // column behind the name may have any type, and some casts turn a value into NULL.
        if self.catalog.casts
            && text.starts_with('(')
            && let Some(close) = matching_close(text, 0)
            && text
                .get(close + 1..)
                .and_then(|rest| rest.strip_prefix("::"))
                .is_some_and(|ty| NUMERIC_TYPES.contains(&ty))
        {
            return text.get(1..close).is_some_and(|inner| {
                let bare = strip_parens(inner);
                !is_marked(inner, bare, self.marked) && self.computed(bare)
            });
        }
        self.numeric_column(text) || self.computed(text)
    }

    fn computed(&self, text: &str) -> bool {
        !is_marked(text, text, self.marked)
            && ((text.starts_with("count(")
                && is_not_null(text, self.catalog.functions, self.marked))
                || self.operation(text, &self.catalog.nested))
    }

    fn operand(&self, text: &str) -> bool {
        // a constant inside parentheses was computed by a node below, which an outer join may have nulled
        let constant = is_number(text)
            || (is_string_constant(text)
                && text.strip_prefix('\'').is_some_and(|rest| {
                    rest.split_once("'::").is_some_and(|(value, ty)| {
                        NUMERIC_TYPES.contains(&ty)
                            && (is_number(value) || matches!(value, "NaN" | "Infinity"))
                    })
                }));
        constant || self.expression(text)
    }

    // a top-level output that is an operation, possibly carried up from a node below
    fn output(&self, text: &str) -> bool {
        let Some(mut inner) = unwrap_parens(text) else {
            return false;
        };
        while let Some(next) = unwrap_parens(inner) {
            inner = next;
        }
        !is_marked(text, inner, self.marked) && self.operation(inner, &self.catalog.arithmetic)
    }
}

/// The columns that scan conditions and arithmetic prove non-NULL. `conditions` is false when a scan condition
/// says nothing about the returned row, and then only the catalog proves an operand.
#[must_use]
pub fn prove(
    plan: &Value,
    column_count: usize,
    origins: &[Option<Origin>],
    catalog: &Catalog,
    conditions: bool,
) -> Proofs {
    let mut proofs = Proofs::none(column_count);
    let Some(node) = root(plan) else {
        return proofs;
    };
    let outputs: Vec<&str> = super::outputs(node).collect();
    if outputs.len() < column_count {
        return proofs;
    }
    let facts = facts(
        node,
        &Context {
            catalog,
            conditions,
        },
    );
    let mut marked = Marked::new();
    mark_joins(node, None, &mut marked);
    mark_set_operations(node, &mut marked);
    let mut aliases = Vec::new();
    collect_aliases(node, &mut aliases);
    let only = match aliases.as_slice() {
        [only] => Some(*only),
        _ => None,
    };
    // an elided partition scan carries the parent's conditions, and only the parent's catalog entry says why
    let inherits = catalog.columns.values().any(|column| column.inherits);
    let arithmetic = Arithmetic {
        catalog,
        facts: &facts,
        marked: &marked,
        only,
        aliases: &aliases,
    };
    for (position, expr) in outputs.iter().take(column_count).enumerate() {
        if let Some(slot) = proofs.arithmetic.get_mut(position) {
            *slot = !inherits && !carries_set_operation(node) && arithmetic.output(expr);
        }
        let Some(origin) = origins.get(position).and_then(Option::as_ref) else {
            continue;
        };
        let Some(qualified) = arithmetic.qualified(expr) else {
            continue;
        };
        let Some((alias, column)) = qualified.split_once('.') else {
            continue;
        };
        let same = column == origin.column
            && aliases.iter().any(|(name, scan)| {
                *name == alias
                    && str_key(scan, "Schema") == Some(origin.schema.as_str())
                    && str_key(scan, "Relation Name") == Some(origin.relation.as_str())
            });
        if let Some(slot) = proofs.filtered.get_mut(position) {
            *slot = same && !marked.contains(expr) && facts.contains(&qualified);
        }
    }
    proofs
}

#[cfg(test)]
mod tests {
    use serde_json::{Value, json};

    use super::{Catalog, Column, Origin, modifies, prove, scanned_relations};

    fn origin(relation: &str, column: &str) -> Origin {
        Origin {
            schema: "s".to_owned(),
            relation: relation.to_owned(),
            column: column.to_owned(),
        }
    }

    // `users(id int4 not null, name text not null, email text, n int4)` and `posts(id int4 not null, n int4)`
    fn catalog() -> Catalog {
        let column = |relation: &str, name: &str, not_null: bool, numeric: bool| {
            let column = Column {
                not_null,
                numeric,
                inherits: false,
            };
            (origin(relation, name), column)
        };
        Catalog {
            columns: [
                column("users", "id", true, true),
                column("users", "name", true, false),
                column("users", "email", false, false),
                column("users", "n", false, true),
                column("posts", "id", true, true),
                column("posts", "n", false, true),
            ]
            .into(),
            strict: ["=", ">", "<"].map(str::to_owned).into(),
            arithmetic: ["+", "-", "*", "/", "%"].map(str::to_owned).into(),
            nested: ["+", "-", "*", "/", "%"].map(str::to_owned).into(),
            casts: true,
            functions: true,
        }
    }

    fn scan(relation: &str, alias: &str, output: &[&str]) -> Value {
        json!({
            "Node Type": "Seq Scan", "Parent Relationship": "Outer", "Schema": "s",
            "Relation Name": relation, "Alias": alias, "Output": output,
        })
    }

    fn filtered(filter: &str) -> Value {
        let mut node = scan("users", "users", &["email"]);
        node["Filter"] = json!(filter);
        node
    }

    fn plan(root: &Value) -> Value {
        json!([{ "Plan": root }])
    }

    fn email_is_filtered(root: &Value) -> bool {
        let origins = [Some(origin("users", "email"))];
        prove(&plan(root), 1, &origins, &catalog(), true).filtered[0]
    }

    fn arithmetic(expression: &str) -> bool {
        let root = scan("users", "users", &[expression]);
        prove(&plan(&root), 1, &[None], &catalog(), true).arithmetic[0]
    }

    #[test]
    fn scan_conditions_that_reject_null_prove_the_column() {
        for filter in [
            "(users.email IS NOT NULL)",
            "(users.email = $1)",
            "(users.email > 'a b'::text)",
            "('a'::text < users.email)",
            "((users.n > 0) AND (users.email IS NOT NULL) AND (users.name = 'x'::text))",
            "((users.email = 'x AND y'::text) AND (users.n > 0))",
        ] {
            assert!(email_is_filtered(&filtered(filter)), "{filter}");
        }
        for key in ["Index Cond", "Recheck Cond"] {
            let mut node = scan("users", "users", &["email"]);
            node[key] = json!("(users.email = $1)");
            assert!(email_is_filtered(&node), "{key}");
        }
    }

    #[test]
    fn other_conditions_prove_nothing() {
        for filter in [
            "((users.email IS NOT NULL) OR (users.n > 0))",
            "(NOT (users.email IS NOT NULL))",
            "(users.email IS NULL)",
            "(users.email IS DISTINCT FROM 'x'::text)",
            "((users.email)::text = 'a'::text)",
            "(upper(users.email) = 'A'::text)",
            "(users.email <= 'a'::text)",
            "(users.email ~~ 'a%'::text)",
            "(users.email = ANY ('{a}'::text[]))",
            "(users.email = posts.email)",
            "(users.email = users.name)",
            "(users.email OPERATOR(public.=) 'a'::text)",
            "(users.email = (InitPlan 1).col1)",
            "(u.email IS NOT NULL)",
            "CASE WHEN (users.n > 0) THEN (users.email IS NOT NULL) ELSE true END",
            "(users.email IS NOT NULL",
        ] {
            assert!(!email_is_filtered(&filtered(filter)), "{filter}");
        }
    }

    #[test]
    fn a_relation_the_catalog_does_not_list_proves_nothing() {
        let origins = [Some(origin("users", "email"))];
        let root = filtered("(users.email IS NOT NULL)");
        let mut unknown = catalog();
        unknown.columns.clear();
        assert!(!prove(&plan(&root), 1, &origins, &unknown, true).filtered[0]);
        assert!(!prove(&plan(&root), 1, &origins, &catalog(), false).filtered[0]);
        // a partition scan under its parent's name is another relation
        let parent = [Some(origin("parent", "email"))];
        assert!(!prove(&plan(&root), 1, &parent, &catalog(), true).filtered[0]);
    }

    #[test]
    fn carriers_keep_a_fact_and_other_nodes_drop_it() {
        let wrap = |kind: &str| {
            json!({ "Node Type": kind, "Output": ["users.email"],
                "Plans": [filtered("(users.email IS NOT NULL)")] })
        };
        for kind in [
            "Sort",
            "Limit",
            "Unique",
            "Gather",
            "WindowAgg",
            "Aggregate",
        ] {
            assert!(email_is_filtered(&wrap(kind)), "{kind}");
        }
        for kind in [
            "Append",
            "Merge Append",
            "SetOp",
            "Recursive Union",
            "Subquery Scan",
            "CTE Scan",
            "ModifyTable",
            "ProjectSet",
            "LockRows",
            "Something New",
        ] {
            assert!(!email_is_filtered(&wrap(kind)), "{kind}");
        }
        let mut grouping = wrap("Aggregate");
        grouping["Grouping Sets"] = json!([]);
        assert!(!email_is_filtered(&grouping));
        let mut subplan = wrap("Result");
        subplan["Plans"][0]["Parent Relationship"] = json!("InitPlan");
        assert!(!email_is_filtered(&subplan));
    }

    #[test]
    fn joins_drop_the_facts_of_the_side_they_null_extend() {
        let join = |join_type: &str, relationship: &str| {
            let mut side = filtered("(users.email IS NOT NULL)");
            side["Parent Relationship"] = json!(relationship);
            let mut other = scan("posts", "posts", &["posts.id"]);
            other["Parent Relationship"] = json!(if relationship == "Outer" {
                "Inner"
            } else {
                "Outer"
            });
            json!({ "Node Type": "Hash Join", "Join Type": join_type,
                "Output": ["users.email"], "Plans": [side, other] })
        };
        for (join_type, outer, inner) in [
            ("Inner", true, true),
            ("Left", true, false),
            ("Right", false, true),
            ("Full", false, false),
            ("Semi", true, false),
            ("Anti", true, false),
            ("Right Semi", false, true),
            ("Right Anti", false, true),
        ] {
            assert_eq!(
                email_is_filtered(&join(join_type, "Outer")),
                outer,
                "{join_type}"
            );
            assert_eq!(
                email_is_filtered(&join(join_type, "Inner")),
                inner,
                "{join_type}"
            );
        }
    }

    #[test]
    fn arithmetic_over_proven_numbers_is_not_null() {
        for expr in [
            "(id + 1)",
            "(users.id - '-1'::integer)",
            "(((id * id))::numeric / 1.5)",
            "((count(*))::double precision % '2'::double precision)",
            "((id + 1) * id)",
            "(((id + 1))::numeric + 1.5)",
            "((users.id + 1))",
            "(count(*) + 1)",
            "((count(*)) + id)",
        ] {
            assert!(arithmetic(expr), "{expr}");
        }
    }

    #[test]
    fn arithmetic_over_anything_else_is_nullable() {
        for expr in [
            "(n + 1)",
            "(id + n)",
            "(id + $1)",
            "(id || 1)",
            "(id ^ 2)",
            "(name + 1)",
            "(id + NULL::integer)",
            "(id + (5))",
            "((5) + 1)",
            "((id)::bigint * id)",
            "((id)::numeric + 1.5)",
            "(id + abs(id))",
            "(id + max(id))",
            "(id + (SubPlan 1))",
            "(COALESCE(n, 0) + id)",
            "((id)::money + id)",
            "(count(*) FILTER (WHERE (id > 1)) + 1)",
            "(- id)",
            "(id)::bigint",
            "id",
        ] {
            assert!(!arithmetic(expr), "{expr}");
        }
    }

    #[test]
    fn an_unsettled_relation_proves_no_operand_from_the_catalog() {
        let mut unsettled = catalog();
        for column in unsettled.columns.values_mut() {
            column.not_null = false;
        }
        let bare = plan(&scan("users", "users", &["(id + 1)"]));
        assert!(!prove(&bare, 1, &[None], &unsettled, true).arithmetic[0]);
        // a condition names the same column as the output, whatever that column is called
        let mut node = scan("users", "users", &["(id + 1)"]);
        node["Filter"] = json!("(users.id > 0)");
        assert!(prove(&plan(&node), 1, &[None], &unsettled, true).arithmetic[0]);
    }

    #[test]
    fn a_filter_proves_an_arithmetic_operand_only_when_conditions_count() {
        let mut node = scan("users", "users", &["(n + 1)"]);
        node["Filter"] = json!("(users.n > 0)");
        assert!(prove(&plan(&node), 1, &[None], &catalog(), true).arithmetic[0]);
        assert!(!prove(&plan(&node), 1, &[None], &catalog(), false).arithmetic[0]);
    }

    #[test]
    fn arithmetic_needs_an_unshadowed_operator_and_function() {
        let mut bare = catalog();
        bare.arithmetic.remove("+");
        let root = plan(&scan("users", "users", &["(id + 1)"]));
        assert!(!prove(&root, 1, &[None], &bare, true).arithmetic[0]);
        let mut shadowed = catalog();
        shadowed.functions = false;
        let counted = plan(&scan("users", "users", &["(count(*) + 1)"]));
        assert!(!prove(&counted, 1, &[None], &shadowed, true).arithmetic[0]);
    }

    #[test]
    fn inherited_relations_and_set_operations_stop_arithmetic() {
        let root = plan(&scan("users", "users", &["(id + 1)"]));
        let mut child = catalog();
        if let Some(column) = child.columns.get_mut(&origin("users", "id")) {
            column.inherits = true;
        }
        assert!(!prove(&root, 1, &[None], &child, true).arithmetic[0]);
        let append = json!({ "Node Type": "Append", "Parent Relationship": "Outer",
            "Plans": [scan("users", "users", &["(id + 1)"])] });
        let limit = json!({ "Node Type": "Limit", "Output": ["(id + 1)"], "Plans": [append] });
        assert!(!prove(&plan(&limit), 1, &[None], &catalog(), true).arithmetic[0]);
    }

    #[test]
    fn an_outer_join_drops_arithmetic_over_its_nullable_side() {
        let mut posts = scan("posts", "p", &["p.id", "(p.id + 1)"]);
        posts["Parent Relationship"] = json!("Inner");
        let join = json!({ "Node Type": "Hash Join", "Join Type": "Left",
            "Output": ["(u.id + 1)", "((p.id + 1))", "(p.id + u.id)"],
            "Plans": [scan("users", "u", &["u.id"]), posts] });
        let proofs = prove(&plan(&join), 3, &[None, None, None], &catalog(), true);
        assert_eq!(proofs.arithmetic, [true, false, false]);
    }

    #[test]
    fn relations_are_only_looked_up_when_a_proof_is_possible() {
        let bare = scan("users", "users", &["email"]);
        assert_eq!(scanned_relations(&plan(&bare)), Vec::new());
        let users = vec![("s".to_owned(), "users".to_owned())];
        assert_eq!(scanned_relations(&plan(&filtered("(users.n > 0)"))), users);
        let computed = scan("users", "users", &["(id + 1)"]);
        assert_eq!(scanned_relations(&plan(&computed)), users);
    }

    #[test]
    fn a_write_anywhere_in_the_plan_is_seen() {
        assert!(!modifies(&plan(&scan("users", "users", &["id"]))));
        let nested = json!({ "Node Type": "CTE Scan",
            "Plans": [{ "Node Type": "ModifyTable", "Parent Relationship": "InitPlan" }] });
        assert!(modifies(&plan(&nested)));
    }
}
