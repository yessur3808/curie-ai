use crate::{
    model::*,
    state::*,
    storage,
    usage::{Usage, parse},
};
use serde_json::json;

#[test]
fn recording_matches_today() {
    let mut s = State::load(Store::default(), 100);
    for (i, (pct, spent, left)) in [
        ("21%", "€0.58", "€2.19"),
        ("73%", "€2.44", "€0.89"),
        ("52%", "€2.60", "€2.39"),
    ]
    .into_iter()
    .enumerate()
    {
        let row = s.db.models()[i].summary(100, Period::Today);
        assert_eq!(row.percent(), pct);
        assert_eq!(s.db.settings.money(row.spent), spent);
        assert_eq!(row.left(s.db.settings), left);
    }
    let mut fields: Vec<_> = s.editor(Some(1)).into_iter().map(|(_, v)| v).collect();
    fields[0] = "4.25".into();
    s.apply(Some(1), &fields).unwrap();
    let data: Store = serde_json::from_str(&serde_json::to_string(&s.db).unwrap()).unwrap();
    assert_eq!(State::load(data, 101).db.demo[1].rates[0], 4.25);
}

#[test]
fn pin_survives_hover_and_exit_until_unpinned() {
    let mut s = State::load(Store::default(), 80);
    s.pin = Some(2);
    s.hover = Some(0);
    assert_eq!(s.open(), Some(0));
    s.hide();
    assert_eq!(s.open(), Some(2));
    s.pin = None;
    s.hide();
    assert_eq!(s.screen, Screen::Dot);
    for screen in [Screen::Sidebar, Screen::Costs, Screen::Edit(None)] {
        s.screen = screen;
        s.hide();
        assert_eq!(s.screen, screen);
    }
}
#[test]
fn manual_edit_is_transactional_and_pages_wrap() {
    let mut s = State::load(Store::default(), 80);
    s.db.settings.source = Source::Manual;
    let mut fields: Vec<_> = s.editor(None).into_iter().map(|(_, v)| v).collect();
    fields[1] = "5".into();
    fields[3] = "2,5".into();
    fields[7] = "1000000".into();
    fields[9] = "1".into();
    for i in 1..=4 {
        fields[0] = format!("Local {i}");
        s.apply(None, &fields).unwrap()
    }
    assert_eq!(s.visible(), 3..4);
    assert!(s.apply(None, &fields).is_err());
    s.change_page(1);
    assert_eq!(s.visible(), 0..3);
    let summary = s.db.manual[0].summary(80, Period::Today);
    assert_eq!(summary.percent(), "70%");
    fields[1] = "NaN".into();
    assert!(s.apply(Some(0), &fields[1..]).is_err());
    assert_eq!(s.db.manual[0].daily, 5.);
}
#[test]
fn provider_counts_do_not_duplicate_cache() {
    let cases = [
        json!({"model":"gpt","usage":{"prompt_tokens":100,"completion_tokens":12,"prompt_tokens_details":{"cached_tokens":40}}}),
        json!({"response":{"model":"gpt","usage":{"input_tokens":100,"output_tokens":12,"input_tokens_details":{"cached_tokens":40}}}}),
        json!({"model":"deepseek","usage":{"prompt_tokens":100,"completion_tokens":12,"prompt_cache_hit_tokens":40}}),
        json!({"model":"kimi","usage":{"prompt_tokens":100,"completion_tokens":12,"cached_tokens":40}}),
        json!({"modelVersion":"gemini","usageMetadata":{"promptTokenCount":100,"candidatesTokenCount":8,"thoughtsTokenCount":4,"cachedContentTokenCount":40}}),
        json!({"model":"claude","usage":{"input_tokens":60,"output_tokens":12,"cache_read_input_tokens":40}}),
    ];
    for v in cases {
        let (_, u) = parse(&v, None).unwrap();
        assert_eq!((u.input, u.cached, u.output, u.tokens()), (60, 40, 12, 112));
    }
    let (_, u) = parse(
        &json!({"input_tokens":60,"cache_creation_input_tokens":26}),
        Some("Claude"),
    )
    .unwrap();
    assert_eq!(u.tokens(), 86);
}
#[test]
fn local_token_budget_and_overage() {
    let (name, u) = parse(
        &json!({"model":"llama","response":"Hello","prompt_eval_count":700,"eval_count":501}),
        None,
    )
    .unwrap();
    let mut m = Model::new(name);
    m.days.insert(101, u);
    m.token_cap = 1000;
    let sum = m.summary(101, Period::Today);
    assert_eq!(sum.percent(), "120%");
    assert_eq!(sum.left(Settings::default()), "0");
    assert_eq!(compact(sum.tokens), "1.2k");
}
#[test]
fn reported_cost_overrides_rates_only_for_that_event() {
    let (_, charge) = parse(&json!({"cost":2.5}), Some("Devin")).unwrap();
    let (_, paid) = parse(&json!({"cost":1.25,"input_tokens":500000}), Some("custom")).unwrap();
    let mut m = Model::new("custom".into());
    m.daily = 5.;
    m.rates = [2., 1., 0.5, 3.];
    let mut all = Usage {
        input: 1_000_000,
        output: 100_000,
        cached: 100_000,
        write: 100_000,
        ..Usage::default()
    };
    all.add(charge);
    all.add(paid);
    m.days.insert(1, all);
    let sum = m.summary(1, Period::Today);
    assert_eq!(sum.tokens, 1_800_000);
    assert!((sum.spent - 6.2).abs() < 1e-8);
    assert_eq!(sum.left(Settings::default()), "€0.00");
}
#[test]
fn rolling_windows_and_retention() {
    let mut db = Store::default();
    for day in 0..=65 {
        db.record(
            day,
            "x".into(),
            Usage {
                cost: 1.,
                ..Usage::default()
            },
        )
        .unwrap()
    }
    let m = &mut db.live[0];
    m.daily = 2.;
    assert_eq!(m.days.len(), 30);
    for p in [Period::Today, Period::Week, Period::Month] {
        let summary = m.summary(65, p);
        assert_eq!(summary.spent, p.days() as f64);
        assert_eq!(summary.percent(), "50%");
    }
    assert_eq!(m.summary(66, Period::Today).spent, 0.);
}
#[test]
fn settings_save_preserves_concurrent_records() {
    let mut db = Store::default();
    db.settings.source = Source::Live;
    let usage = Usage {
        input: 10,
        ..Usage::default()
    };
    db.record(1, "a".into(), usage).unwrap();
    let mut draft = State::load(db.clone(), 1);
    draft.db.live[0].daily = 20.;
    db.record(1, "a".into(), usage).unwrap();
    db.record(1, "b".into(), usage).unwrap();
    draft.save_into(&mut db);
    assert_eq!(db.live.len(), 2);
    assert_eq!(db.live[0].daily, 20.);
    assert_eq!(db.live[0].days[&1].input, 20);
}
#[test]
fn rejects_missing_or_impossible_usage() {
    for v in [
        json!({}),
        json!({"cost":-1}),
        json!({"input_tokens":2.1}),
        json!({"prompt_tokens":10,"cached_tokens":20}),
        json!({"eval_count":-1}),
    ] {
        assert!(parse(&v, Some("m")).is_err());
    }
}
#[test]
fn concurrent_writers_and_malformed_file() {
    let dir = std::env::temp_dir().join(format!("tokenrail-test-{}", std::process::id()));
    std::fs::create_dir(&dir).unwrap();
    std::thread::scope(|scope| {
        for _ in 0..8 {
            scope.spawn(|| {
                storage::update(&dir, |db| {
                    db.record(
                        1,
                        "model".into(),
                        Usage {
                            input: 2,
                            ..Usage::default()
                        },
                    )
                })
                .unwrap()
            });
        }
    });
    assert_eq!(storage::read(&dir).unwrap().live[0].days[&1].input, 16);
    std::fs::write(dir.join("usage.json"), "broken").unwrap();
    assert!(storage::update(&dir, |_| Ok(())).is_err());
    assert_eq!(
        std::fs::read_to_string(dir.join("usage.json")).unwrap(),
        "broken"
    );
    std::fs::remove_dir_all(dir).unwrap();
}
#[test]
fn devin_uses_snapshots_and_excludes_old_dates() {
    let mut db = Store::default();
    let report = json!({"consumption_by_date":[{"date":20000*86400+28800,"acus":3.5},{"date":19970*86400+28800,"acus":4.0}]});
    for _ in 0..2 {
        db.devin(20000, &report, 2., 10.).unwrap()
    }
    assert_eq!(db.live[0].days.len(), 1);
    assert_eq!(db.live[0].summary(20000, Period::Today).percent(), "70%");
    assert!(db.devin(20000, &report, -1., 1.).is_err());
}
