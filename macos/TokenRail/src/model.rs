use crate::usage::{Usage, valid_name};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

#[derive(Default, Clone, Copy, PartialEq, Serialize, Deserialize, Debug)]
pub enum Source {
    #[default]
    Demo,
    Manual,
    Live,
}
#[derive(Default, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub enum Display {
    #[default]
    Percent,
    Money,
    Tokens,
}
#[derive(Default, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub enum Period {
    #[default]
    Today,
    Week,
    Month,
}
impl Period {
    pub fn days(self) -> i32 {
        match self {
            Self::Today => 1,
            Self::Week => 7,
            Self::Month => 30,
        }
    }
}
#[derive(Default, Clone, Copy, Serialize, Deserialize)]
pub struct Settings {
    pub source: Source,
    pub display: Display,
    pub period: Period,
    pub usd: bool,
}
impl Settings {
    pub fn money(self, amount: f64) -> String {
        let symbol = if self.usd { "$" } else { "€" };
        if amount > 0. && amount < 0.005 {
            format!("<{symbol}0.01")
        } else if amount >= 10000. {
            format!("{symbol}{}", compact(amount.round() as u64))
        } else {
            format!("{symbol}{amount:.2}")
        }
    }
}
pub fn compact(n: u64) -> String {
    for (unit, scale) in [
        ("T", 1_000_000_000_000),
        ("B", 1_000_000_000),
        ("M", 1_000_000),
        ("k", 1_000),
    ] {
        if n >= scale {
            return format!("{:.1}{unit}", n as f64 / scale as f64);
        }
    }
    n.to_string()
}

#[derive(Clone, Serialize, Deserialize)]
pub struct Model {
    pub name: String,
    pub daily: f64,
    pub token_cap: u64,
    pub rates: [f64; 4],
    pub days: BTreeMap<i32, Usage>,
}
impl Model {
    pub fn new(name: String) -> Self {
        Self {
            name,
            daily: 0.,
            token_cap: 100_000,
            rates: [0.; 4],
            days: BTreeMap::new(),
        }
    }

    pub fn summary(&self, today: i32, period: Period) -> Summary {
        let days = period.days();
        let mut u = Usage::default();
        for (_, usage) in self.days.range(today - days + 1..=today) {
            u.add(*usage)
        }
        let [input, output, cached, write] = self.rates;
        let spent = u.cost
            + (u.input as f64 * input
                + u.output as f64 * output
                + u.cached as f64 * cached
                + u.write as f64 * write)
                / 1e6;
        Summary {
            spent,
            budget: self.daily * days as f64,
            tokens: u.tokens(),
            cap: self.token_cap * days as u64,
        }
    }
}
#[derive(Default, Clone, Copy)]
pub struct Summary {
    pub spent: f64,
    pub budget: f64,
    pub tokens: u64,
    pub cap: u64,
}
impl Summary {
    pub fn fraction(self) -> f64 {
        if self.budget > 0. {
            self.spent / self.budget
        } else if self.cap > 0 {
            self.tokens as f64 / self.cap as f64
        } else {
            0.
        }
    }
    pub fn percent(self) -> String {
        if self.budget == 0. && self.tokens == 0 && self.spent > 0. {
            return "—".into();
        }
        let pct = self.fraction() * 100.;
        if pct > 999. {
            "999%+".into()
        } else {
            format!("{pct:.0}%")
        }
    }
    #[cfg(any(test, target_os = "macos"))]
    pub fn left(self, s: Settings) -> String {
        if self.budget > 0. {
            s.money((self.budget - self.spent).max(0.))
        } else {
            if self.tokens == 0 && self.spent > 0. {
                "—".into()
            } else {
                compact(self.cap.saturating_sub(self.tokens))
            }
        }
    }
}

#[derive(Default, Clone, Serialize, Deserialize)]
pub struct Store {
    pub settings: Settings,
    pub demo_rates: Option<[[f64; 4]; 3]>,
    pub manual: Vec<Model>,
    pub live: Vec<Model>,
    #[cfg(any(test, target_os = "macos"))]
    #[serde(skip)]
    pub demo: Vec<Model>,
}
impl Store {
    #[cfg(any(test, target_os = "macos"))]
    pub fn models(&self) -> &[Model] {
        match self.settings.source {
            Source::Manual => &self.manual,
            Source::Live => &self.live,
            Source::Demo => &self.demo,
        }
    }
    #[cfg(any(test, target_os = "macos"))]
    pub fn models_mut(&mut self) -> &mut Vec<Model> {
        match self.settings.source {
            Source::Manual => &mut self.manual,
            Source::Live => &mut self.live,
            Source::Demo => &mut self.demo,
        }
    }
    #[cfg(any(test, target_os = "macos"))]
    pub fn examples(&mut self, today: i32) {
        self.demo.clear();
        for (name, daily, input, output) in [
            ("GPT-6.3 Astra", 2.77, 24000, 10000),
            ("Claude Sonnet 5.5", 3.33, 74000, 50000),
            ("Decider v1.3", 4.99, 90000, 50000),
        ] {
            let mut m = Model::new(name.into());
            m.daily = daily;
            m.rates = self
                .demo_rates
                .map(|r| r[self.demo.len()])
                .unwrap_or([10., 34., 1., 12.5]);
            for ago in 0..30 {
                let factor = if ago == 0 {
                    100
                } else {
                    20 + ((ago as u64 * 47) % 95)
                };
                m.days.insert(
                    today - ago,
                    Usage {
                        input: input * factor / 100,
                        output: output * factor / 100,
                        ..Usage::default()
                    },
                );
            }
            self.demo.push(m);
        }
    }
    pub fn record(&mut self, today: i32, name: String, usage: Usage) -> Result<(), String> {
        valid_name(&name)?;
        let index = self
            .live
            .iter()
            .position(|m| m.name == name)
            .unwrap_or(self.live.len());
        if index == self.live.len() {
            if index >= 128 {
                return Err("Live feed full. Remove unused models in Token costs.".into());
            }
            self.live.push(Model::new(name));
        }
        let model = &mut self.live[index];
        model.days.retain(|day, _| *day > today - 30);
        let u = model.days.entry(today).or_default();
        if u.tokens() > 1_000_000_000_000_000 || u.cost > 1e15 {
            return Err("Daily usage limit exceeded".into());
        }
        u.add(usage);
        Ok(())
    }
}

impl Store {
    /// A Devin report contains daily snapshots, unlike the per-call deltas in record.
    pub fn devin(
        &mut self,
        today: i32,
        report: &serde_json::Value,
        rate: f64,
        budget: f64,
    ) -> Result<(), String> {
        if !(0.0..=1e9).contains(&rate) || !(0.0..=1e12).contains(&budget) || budget == 0. {
            return Err("Provide a nonnegative price per ACU and a positive daily budget".into());
        }
        let rows = report["consumption_by_date"]
            .as_array()
            .ok_or("Expected a Devin daily consumption report")?;
        let mut totals = BTreeMap::new();
        for row in rows {
            let seconds = row["date"]
                .as_i64()
                .filter(|t| (1_000_000_000..10_000_000_000).contains(t))
                .ok_or("Expected Unix seconds for Devin date")?;
            // Use the date of the billing day's 08:00 UTC boundary.
            let day = (seconds / 86400) as i32;
            let cost = row["acus"]
                .as_f64()
                .filter(|n| (0.0..=1e9).contains(n))
                .ok_or("Invalid ACU count")?
                * rate;
            if day > today - 30 && day <= today {
                totals.insert(
                    day,
                    Usage {
                        cost,
                        ..Usage::default()
                    },
                );
            }
        }
        if totals.is_empty() {
            return Err("No Devin dates in the last 30 days".into());
        }
        let name = "Devin · ACUs";
        if !self.live.iter().any(|m| m.name == name) {
            if self.live.len() >= 128 {
                return Err("Live feed full".into());
            }
            self.live.push(Model::new(name.into()));
        }
        let model = self.live.iter_mut().find(|m| m.name == name).unwrap();
        model.daily = budget;
        model.days.retain(|day, _| *day > today - 30);
        model.days.extend(totals);
        Ok(())
    }
}
