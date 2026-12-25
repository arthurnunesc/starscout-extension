use serde::Serialize;

use crate::{
    github::LookupFailure,
    repository::{Aggregate, Metadata},
};

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Integrity {
    repo: String,
    pub analyzed: bool,
    github_repo_id: Option<i64>,
    current_stars: Option<i64>,
    suspected_non_legit_stars: Option<i64>,
    estimated_legit_stars: Option<i64>,
    suspected_non_legit_percent: Option<f64>,
    breakdown: Option<Breakdown>,
    analyzed_through: Option<String>,
    data_source: &'static str,
    warnings: Vec<&'static str>,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct Breakdown {
    low_activity: i32,
    lockstep: i32,
    overlap: i32,
}

const SOURCE: &str = "StarScout Zenodo dataset";

impl Integrity {
    pub fn missing(repo: String) -> Self {
        Self {
            repo,
            analyzed: false,
            github_repo_id: None,
            current_stars: None,
            suspected_non_legit_stars: None,
            estimated_legit_stars: None,
            suspected_non_legit_percent: None,
            breakdown: None,
            analyzed_through: None,
            data_source: SOURCE,
            warnings: vec!["Repository has no StarScout suspicious-star aggregate."],
        }
    }

    pub fn analyzed(key: String, a: Aggregate, m: Result<Metadata, LookupFailure>) -> Self {
        let suspected = i64::from(a.suspected_non_legit_stars);
        let mut warnings = Vec::new();
        let (repo, id, current) = match m {
            Ok(m) => (
                m.canonical_full_name,
                Some(m.github_repo_id),
                i64::from(m.stargazers_count),
            ),
            Err(e) => {
                warnings.push(match e {
                    LookupFailure::NotFound => "GitHub repository metadata was not found; using StarScout count denominator.",
                    LookupFailure::RateLimited => "GitHub repository metadata is rate limited; using StarScout count denominator.",
                    LookupFailure::Failed => "GitHub repository metadata lookup failed; using StarScout count denominator.",
                });
                (key, None, suspected)
            }
        };
        if current < suspected {
            warnings.push("Current star count is lower than suspected suspicious-star count.");
        }
        Self {
            repo,
            analyzed: true,
            github_repo_id: id,
            current_stars: Some(current),
            suspected_non_legit_stars: Some(suspected),
            estimated_legit_stars: Some((current - suspected).max(0)),
            suspected_non_legit_percent: Some(percent(suspected, current)),
            breakdown: Some(Breakdown {
                low_activity: a.low_activity_count,
                lockstep: a.lockstep_count,
                overlap: a.overlap_count,
            }),
            analyzed_through: Some(a.analyzed_through),
            data_source: SOURCE,
            warnings,
        }
    }
}

fn percent(n: i64, d: i64) -> f64 {
    if d <= 0 {
        return 0.0;
    }
    // Round the actual binary float to two decimal places (nearest, ties even).
    // Multiplying by 100 again before rounding can introduce false ties.
    let raw = (n as f64 / d as f64) * 100.0;
    format!("{raw:.2}").parse().expect("formatted finite float")
}

#[test]
fn rounding_matches_python() {
    for (n, d, expected) in [
        (1, 32, 3.12),
        (3, 32, 9.38),
        (1, 160, 0.62),
        (1, 3, 33.33),
        (1_000_000_000, 3, 33_333_333_333.33),
        (25, 10, 250.0),
        (25, 0, 0.0),
    ] {
        assert_eq!(percent(n, d), expected);
    }
}
