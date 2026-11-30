use serde_json::Value;
use starscout_api::config::Config;

#[test]
fn settings_preserve_compatible_defaults_and_full_match_cors() {
    let default =
        Config::load(|key| (key == "STARSCOUT_DATABASE_URL").then(|| "fixture".into())).unwrap();
    assert_eq!(default.name, "StarScout API");
    assert_eq!(default.version, "0.1.0");
    assert!(default.docs);
    assert!(default.cors.is_match("https://github.com"));
    assert!(default.cors.is_match("http://127.0.0.1:8000"));
    assert!(!default.cors.is_match("https://github.com.attacker.example"));
    assert!(Config::load(|_| None).is_err());
    let configured = |pattern: &str| {
        Config::load(|key| match key {
            "STARSCOUT_DATABASE_URL" => Some("fixture".into()),
            "STARSCOUT_CORS_ALLOW_ORIGIN_REGEX" => Some(pattern.into()),
            "STARSCOUT_LOG_LEVEL" => Some("warning".into()),
            "STARSCOUT_ENABLE_DOCS" => Some("off".into()),
            _ => None,
        })
    };
    let custom = configured(r"https://example\.test").unwrap();
    assert!(custom.cors.is_match("https://example.test"));
    assert!(!custom.cors.is_match("https://example.test/path"));
    assert!(!custom.docs);
    assert_eq!(custom.log_level, tracing::Level::WARN);
    assert!(configured(r"(?<=prefix)origin").is_err());
}

#[test]
fn reviewed_schema_matches_reference_capture() {
    let reviewed: Value = serde_json::from_str(include_str!("../openapi.json")).unwrap();
    let capture: Value = serde_json::from_str(include_str!("fixtures/wire.json")).unwrap();
    assert_eq!(reviewed, capture["openapi"]["body"]);
}
