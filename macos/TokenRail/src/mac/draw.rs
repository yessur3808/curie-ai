//! AppKit only asks for a new frame when visible state changes.
use super::*;
use objc2::runtime::AnyObject;
use std::collections::HashMap;

const INK: u32 = 0x060708;
const WHITE: u32 = 0xf8f8fa;
const DIM: u32 = 0xa4a5ab;
const MUTE: u32 = 0x77797f;
const LINE: u32 = 0x222326;
const MINT: u32 = 0x5af7cc;
const RED: u32 = 0xff6477;
const PURPLE: u32 = 0xb48aff;

pub fn color(c: u32) -> Retained<NSColor> {
    let channel = |n: u32| ((c >> n) & 255) as f64 / 255.;
    NSColor::colorWithSRGBRed_green_blue_alpha(channel(16), channel(8), channel(0), 1.)
}
fn rounded(r: NSRect, radius: f64, c: u32) {
    color(c).setFill();
    NSBezierPath::bezierPathWithRoundedRect_xRadius_yRadius(r, radius, radius).fill()
}
fn circle(x: f64, y: f64, r: f64, c: u32) {
    rounded(rect(x - r, y - r, r * 2., r * 2.), r, c)
}
fn line(x: f64, y: f64, width: f64) {
    rounded(rect(x, y, width, 1.), 0., LINE)
}
fn text(s: &str, x: f64, y: f64, size: f64, c: u32, align: f64, width: f64) {
    let font = NSFont::systemFontOfSize_weight(size, if size >= 14. { 0.12 } else { 0. });
    let fg = color(c);
    // Both values are immutable objects of the types required by these AppKit keys.
    unsafe {
        let attrs = NSDictionary::<NSString, AnyObject>::from_slices(
            &[NSFontAttributeName, NSForegroundColorAttributeName],
            &[&font, &fg],
        );
        let mut label = NSString::from_str(s);
        let mut measured = label.sizeWithAttributes(Some(&attrs));
        if measured.width > width {
            let mut end = s.len();
            while measured.width > width && end > 0 {
                end = s[..end].char_indices().next_back().unwrap().0;
                label = NSString::from_str(&format!("{}…", &s[..end]));
                measured = label.sizeWithAttributes(Some(&attrs));
            }
        }
        label.drawAtPoint_withAttributes(
            NSPoint::new(x - measured.width * align, y - measured.height / 2.),
            Some(&attrs),
        );
    }
}
fn left(s: &str, x: f64, y: f64, size: f64, c: u32, w: f64) {
    text(s, x, y, size, c, 0., w)
}
fn mid(s: &str, x: f64, y: f64, size: f64, c: u32, w: f64) {
    text(s, x, y, size, c, 0.5, w)
}
fn right(s: &str, x: f64, y: f64, size: f64, c: u32, w: f64) {
    text(s, x, y, size, c, 1., w)
}

// Rounded outside corners and concave shoulders where a tab joins the rail.
fn tab(x: f64, y: f64, w: f64, h: f64, r: f64, lip: f64) {
    let p = NSBezierPath::bezierPath();
    let pt = NSPoint::new;
    let a = x + w;
    let b = y + h;
    let k = 0.55228475;
    p.moveToPoint(pt(a, y - lip));
    p.curveToPoint_controlPoint1_controlPoint2(
        pt(a - lip, y),
        pt(a, y - lip + k * lip),
        pt(a - lip + k * lip, y),
    );
    p.lineToPoint(pt(x + r, y));
    p.curveToPoint_controlPoint1_controlPoint2(
        pt(x, y + r),
        pt(x + r - k * r, y),
        pt(x, y + r - k * r),
    );
    p.lineToPoint(pt(x, b - r));
    p.curveToPoint_controlPoint1_controlPoint2(
        pt(x + r, b),
        pt(x, b - r + k * r),
        pt(x + r - k * r, b),
    );
    p.lineToPoint(pt(a - lip, b));
    p.curveToPoint_controlPoint1_controlPoint2(
        pt(a, b + lip),
        pt(a - lip + k * lip, b),
        pt(a, b + lip - k * lip),
    );
    p.closePath();
    color(INK).setFill();
    p.fill();
}

fn provider(name: &str) -> (&'static str, u32) {
    let n = name.to_lowercase();
    for (terms, id, c) in [
        (
            &["gpt", "openai", "codex", "o1-", "o3-", "o4-"][..],
            "openai",
            PURPLE,
        ),
        (&["claude", "anthropic"], "claude", RED),
        (&["gemini", "gemma"], "gemini", 0x6ba6ff),
        (&["devin"], "devin", 0x72dcff),
        (&["deepseek"], "deepseek", 0x598cff),
        (&["kimi", "moonshot"], "kimi", 0xffae54),
        (&["decider", "perplexity", "sonar"], "perplexity", MINT),
        (&["ollama", "llama"], "ollama", 0xb8ed76),
    ] {
        if terms.iter().any(|t| n.contains(t)) {
            return (id, c);
        }
    }
    ("", MINT)
}
macro_rules! asset {
    ($name:literal) => {
        include_bytes!(concat!("../../icons/", $name, ".svg")).as_slice()
    };
}
#[derive(Default)]
pub struct Icons(HashMap<&'static str, Retained<NSImage>>);
impl Icons {
    fn draw(&mut self, name: &str, x: f64, y: f64, d: f64) {
        let (id, c) = provider(name);
        let bytes = match id {
            "openai" => asset!("openai"),
            "claude" => asset!("claude"),
            "devin" => asset!("devin"),
            "gemini" => asset!("gemini"),
            "deepseek" => asset!("deepseek"),
            "kimi" => asset!("kimi"),
            "ollama" => asset!("ollama"),
            "perplexity" => asset!("perplexity"),
            _ => &[][..],
        };
        if !bytes.is_empty()
            && !self.0.contains_key(id)
            && let Some(img) = NSImage::initWithData(NSImage::alloc(), &NSData::with_bytes(bytes))
        {
            self.0.insert(id, img);
        }
        if let Some(img) = self.0.get(id) {
            unsafe {
                img.drawInRect_fromRect_operation_fraction_respectFlipped_hints(
                    rect(x - d / 2., y - d / 2., d, d),
                    NSRect::ZERO,
                    NSCompositingOperation::SourceOver,
                    1.,
                    true,
                    None,
                )
            }
        } else {
            mid(
                &name.chars().take(1).collect::<String>().to_uppercase(),
                x,
                y,
                d * 0.86,
                c,
                d,
            )
        }
    }
}

fn ring(x: f64, y: f64, f: f64, c: u32) {
    let track = NSBezierPath::bezierPathWithOvalInRect(rect(x - 18., y - 18., 36., 36.));
    track.setLineWidth(4.);
    color(0x292a2c).setStroke();
    track.stroke();
    if f > 0. {
        let arc = NSBezierPath::bezierPath();
        arc.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_clockwise(
            NSPoint::new(x, y),
            18.,
            -90.,
            -90. + 360. * f.min(1.),
            false,
        );
        arc.setLineCapStyle(NSLineCapStyle::Round);
        arc.setLineWidth(3.5);
        color(c).setStroke();
        arc.stroke();
    }
}
fn pin(x: f64, y: f64, active: bool, c: u32) {
    let p = NSBezierPath::bezierPath();
    p.moveToPoint(NSPoint::new(x - 3., y - 6.));
    for (dx, dy) in [
        (3., -6.),
        (3., -4.),
        (2., -4.),
        (2., -1.),
        (4., 2.),
        (-4., 2.),
        (-2., -1.),
        (-2., -4.),
        (-3., -4.),
    ] {
        p.lineToPoint(NSPoint::new(x + dx, y + dy));
    }
    p.closePath();
    if active {
        color(c).setFill();
        p.fill()
    }
    p.moveToPoint(NSPoint::new(x, y + 2.));
    p.lineToPoint(NSPoint::new(x, y + 6.));
    color(if active { c } else { DIM }).setStroke();
    p.setLineWidth(1.2);
    p.stroke();
}
fn gear(x: f64, y: f64) {
    circle(x, y, 22., INK);
    let p = NSBezierPath::bezierPath();
    for i in 0..32 {
        let a = std::f64::consts::TAU * i as f64 / 32.;
        let r = if i % 4 < 2 { 10. } else { 7.8 };
        let point = NSPoint::new(x + r * a.cos(), y + r * a.sin());
        if i == 0 {
            p.moveToPoint(point)
        } else {
            p.lineToPoint(point)
        }
    }
    p.closePath();
    p.appendBezierPathWithOvalInRect(rect(x - 3., y - 3., 6., 6.));
    color(WHITE).setStroke();
    p.setLineJoinStyle(NSLineJoinStyle::Round);
    p.setLineWidth(1.7);
    p.stroke();
}
pub fn size(s: &State) -> (f64, f64) {
    match s.screen {
        Screen::Dot => (19., 104.),
        Screen::Rail => (
            if s.open().is_some() { 254. } else { 68. },
            110. + s.visible().len().max(1) as f64 * 88. + if s.pages() > 1 { 26. } else { 0. },
        ),
        _ => (360., 544.),
    }
}
pub struct Canvas<'a> {
    pub icons: &'a mut Icons,
    pub hits: &'a mut Vec<(NSRect, Action)>,
}
impl Canvas<'_> {
    fn hit(&mut self, r: NSRect, a: Action) {
        self.hits.push((r, a))
    }
    pub fn paint(&mut self, s: &State) {
        self.hits.clear();
        let (w, h) = size(s);
        match s.screen {
            Screen::Dot => {
                tab(0., 14., w, 76., 9., 14.);
                circle(10., 52., 2.3, WHITE)
            }
            Screen::Rail => self.rail(s, w, h),
            _ => self.settings(s),
        }
    }
    fn rail(&mut self, s: &State, w: f64, h: f64) {
        let prefs = s.db.settings;
        let x = w - 34.;
        tab(w - 68., 24., 68., h - 104., 24., 24.);
        if s.visible().is_empty() {
            mid("+", x, 59., 24., WHITE, 42.);
            mid("Model", x, 87., 11., DIM, 58.);
            self.hit(rect(w - 68., 24., 68., 88.), Action::Costs);
        }
        for (slot, i) in s.visible().enumerate() {
            let m = &s.db.models()[i];
            let summary = m.summary(s.day, prefs.period);
            let y = 24. + slot as f64 * 88.;
            let c = provider(&m.name).1;
            if s.open() == Some(i) {
                // At the outer ends cover the rail's rounded corner seamlessly.
                let join = if slot == 0 || i + 1 == s.visible().end {
                    24.
                } else {
                    0.
                };
                tab(
                    0.,
                    y,
                    w - 68. + join,
                    88.,
                    22.,
                    if join > 0. { 0. } else { 21. },
                );
                if slot == 0 && i + 1 < s.visible().end {
                    tab(0., y + 32., w - 68., 56., 20., 21.)
                }
                if slot != 0 && i + 1 == s.visible().end {
                    tab(0., y, w - 68., 56., 20., 21.)
                }
                left(&m.name, 18., y + 20., 12., WHITE, 134.);
                pin(168., y + 20., s.pin == Some(i), c);
                self.hit(rect(147., y, 39., 40.), Action::Pin(i));
                let token = (prefs.display == Display::Tokens || summary.budget == 0.)
                    && !(summary.tokens == 0 && summary.spent > 0.);
                let spent = if token {
                    compact(summary.tokens)
                } else {
                    prefs.money(summary.spent)
                };
                let left_value = if token && summary.cap > 0 {
                    compact(summary.cap.saturating_sub(summary.tokens))
                } else {
                    summary.left(prefs)
                };
                for (j, (value, desc)) in [
                    (spent, if token { "Tokens" } else { "Spent" }),
                    (
                        left_value,
                        if token && summary.cap == 0 {
                            "Funds left"
                        } else {
                            "Left"
                        },
                    ),
                ]
                .iter()
                .enumerate()
                {
                    let col = 18. + j as f64 * 85.;
                    left(value, col, y + 47., 17., WHITE, 83.);
                    left(desc, col, y + 68., 11., DIM, 80.);
                }
            }
            ring(x, y + 33., summary.fraction(), c);
            self.icons.draw(&m.name, x, y + 33., 19.);
            let label = match prefs.display {
                Display::Percent => summary.percent(),
                Display::Money => format!("{} · {}", prefs.money(summary.spent), summary.percent()),
                Display::Tokens => compact(summary.tokens),
            };
            mid(
                &label,
                x,
                y + 65.,
                if prefs.display == Display::Money {
                    9.
                } else {
                    13.
                },
                WHITE,
                66.,
            );
            self.hit(rect(w - 68., y, 68., 88.), Action::Pin(i));
        }
        if s.pages() > 1 {
            self.pager(s, x, h - 97., 56.)
        }
        gear(x, h - 39.);
        self.hit(rect(x - 24., h - 63., 48., 48.), Action::Sidebar);
    }
    fn pager(&mut self, s: &State, x: f64, y: f64, width: f64) {
        mid("‹", x - width / 2. + 6., y, 18., DIM, 12.);
        mid("›", x + width / 2. - 6., y, 18., DIM, 12.);
        mid(
            &format!("{}/{}", s.page + 1, s.pages()),
            x,
            y,
            10.,
            WHITE,
            width - 20.,
        );
        self.hit(
            rect(x - width / 2. - 4., y - 12., width / 2. + 4., 24.),
            Action::Page(-1),
        );
        self.hit(rect(x, y - 12., width / 2. + 4., 24.), Action::Page(1));
    }
    fn segment(&mut self, y: f64, title: &str, items: &[&str], index: usize, row: usize) {
        left(title, 20., y, 12., DIM, 315.);
        rounded(rect(20., y + 15., 320., 39.), 11., 0x101113);
        let step = 314. / items.len() as f64;
        for (i, label) in items.iter().enumerate() {
            let x = 23. + step * i as f64;
            let r = rect(x, y + 18., step, 33.);
            if i == index {
                rounded(r, 8., 0x2b2c2f)
            }
            mid(
                label,
                x + step / 2.,
                y + 34.,
                12.,
                if i == index { WHITE } else { DIM },
                step - 4.,
            );
            self.hit(r, Action::Select(row, i))
        }
    }
    fn settings(&mut self, s: &State) {
        tab(0., 22., 360., 460., 26., 22.);
        gear(326., 511.);
        self.hit(rect(302., 487., 48., 48.), Action::Cancel);
        circle(326., 51., 13., 0x151618);
        mid("×", 326., 50., 17., DIM, 20.);
        self.hit(rect(306., 31., 40., 40.), Action::Cancel);
        let prefs = s.db.settings;
        if let Screen::Edit(index) = s.screen {
            let name = index
                .map(|i| s.db.models()[i].name.as_str())
                .unwrap_or("Add model");
            left(name, 20., 51., 16., WHITE, 275.);
            for (i, (label, _)) in s.editor(index).iter().enumerate() {
                let y = 86. + i as f64 * 30.;
                left(label, 20., y, 12., DIM, 144.);
                rounded(rect(162., y - 13., 178., 26.), 7., 0x1b1c1f)
            }
            if index.is_some() && prefs.source != Source::Demo {
                left(
                    if s.confirm {
                        "Click again to remove usage"
                    } else {
                        "Remove model"
                    },
                    20.,
                    374.,
                    12.,
                    RED,
                    290.,
                );
                self.hit(rect(16., 362., 250., 24.), Action::Remove);
            }
            if s.error.is_empty() {
                left(
                    if prefs.source == Source::Demo {
                        "Example rates per million tokens."
                    } else {
                        "A zero spend limit uses the daily token limit."
                    },
                    20.,
                    401.,
                    12.,
                    DIM,
                    320.,
                );
            }
        } else {
            for (label, x, screen, action) in [
                ("Sidebar", 20., Screen::Sidebar, Action::Sidebar),
                ("Token costs", 96., Screen::Costs, Action::Costs),
            ] {
                left(
                    label,
                    x,
                    51.,
                    16.,
                    if screen == s.screen { WHITE } else { MUTE },
                    115.,
                );
                self.hit(
                    rect(x - 4., 33., if x < 90. { 74. } else { 125. }, 36.),
                    action,
                )
            }
            if s.screen == Screen::Sidebar {
                self.segment(
                    90.,
                    "Show on the rings",
                    &[
                        "Percent",
                        if prefs.usd { "$ and %" } else { "€ and %" },
                        "Tokens",
                    ],
                    prefs.display as usize,
                    0,
                );
                self.segment(
                    166.,
                    "Usage data",
                    &["Demo", "Manual", "Live feed"],
                    prefs.source as usize,
                    1,
                );
                self.segment(
                    242.,
                    "Period",
                    &["Today", "Last 7 days", "Last 30 days"],
                    prefs.period as usize,
                    2,
                );
                let (a, b) = match prefs.source {
                    Source::Demo => (
                        "Sample usage with example rates. Each ring",
                        "shows the share of its model’s budget used.",
                    ),
                    Source::Manual => (
                        "Add a model under Token costs and enter",
                        "today’s counts or charges. Limits reset daily.",
                    ),
                    Source::Live => (
                        "Send usage with tokenrail record. Set rates",
                        "and daily limits for each model in Token costs.",
                    ),
                };
                left(a, 20., 325., 12., DIM, 320.);
                left(b, 20., 343., 12., DIM, 320.);
                left(
                    if prefs.usd {
                        "Currency    $ USD  ⇄"
                    } else {
                        "Currency    € EUR  ⇄"
                    },
                    20.,
                    380.,
                    12.,
                    WHITE,
                    195.,
                );
                self.hit(rect(14., 361., 190., 39.), Action::Currency);
                right("Quit TokenRail", 340., 380., 12., DIM, 115.);
                self.hit(rect(222., 361., 121., 39.), Action::Quit);
            } else {
                self.costs(s)
            }
        }
        if !s.error.is_empty() {
            left(&s.error, 20., 402., 12., RED, 320.)
        }
        let r = rect(16., 421., 328., 45.);
        rounded(r, 22.5, WHITE);
        mid(
            if matches!(s.screen, Screen::Edit(_)) {
                "Done"
            } else {
                "Save changes"
            },
            180.,
            443.,
            14.,
            INK,
            300.,
        );
        self.hit(r, Action::Save)
    }
    fn costs(&mut self, s: &State) {
        let prefs = s.db.settings;
        let models = s.db.models();
        let headers = if s.detail {
            ["Tokens", "In / 1M", "Out / 1M"]
        } else {
            ["Used", "Spent", "Left"]
        };
        left("Model", 20., 88., 11., MUTE, 90.);
        let columns = [207., 273., 340.];
        for (label, x) in headers.iter().zip(columns) {
            right(label, x, 88., 11., MUTE, 62.)
        }
        let mut total = Summary::default();
        let mut token_only = false;
        let mut money_only = false;
        for m in models {
            let sum = m.summary(s.day, prefs.period);
            total.tokens += sum.tokens;
            total.cap += sum.cap;
            total.spent += sum.spent;
            total.budget += sum.budget;
            token_only |= sum.budget == 0.;
            money_only |= sum.budget > 0.;
        }
        for (slot, i) in s.visible().enumerate() {
            let m = &models[i];
            let sum = m.summary(s.day, prefs.period);
            let y = 118. + slot as f64 * 37.;
            self.icons.draw(&m.name, 28., y, 15.);
            left(&m.name, 43., y, 12., WHITE, 103.);
            let values = if s.detail {
                [
                    compact(sum.tokens),
                    m.rates[0].to_string(),
                    m.rates[1].to_string(),
                ]
            } else {
                [sum.percent(), prefs.money(sum.spent), sum.left(prefs)]
            };
            for (value, x) in values.iter().zip(columns) {
                right(value, x, y, 12., WHITE, 62.)
            }
            self.hit(rect(12., y - 18., 336., 36.), Action::Edit(Some(i)));
        }
        if models.is_empty() {
            mid("No usage yet", 180., 137., 15., WHITE, 310.);
            mid(
                "Add a model below to get started.",
                180.,
                164.,
                12.,
                DIM,
                310.,
            );
        }
        line(20., 213., 320.);
        if s.detail {
            left(
                "Select a model to see its cache rates.",
                20.,
                237.,
                12.,
                DIM,
                320.,
            );
        } else {
            left("Total", 20., 237., 14., WHITE, 100.);
            let mixed = token_only && money_only || models.is_empty();
            let mut values = [total.percent(), prefs.money(total.spent), total.left(prefs)];
            if mixed {
                values[0] = "—".into();
                values[2] = "—".into()
            }
            for (value, x) in values.iter().zip(columns) {
                right(value, x, 237., 13., WHITE, 64.)
            }
        }
        let label = match prefs.source {
            Source::Demo => "Demo estimates use example rates.",
            Source::Live => "Set prices for each model. Rates start at zero.",
            Source::Manual => "Select a model to edit today's usage and rates.",
        };
        left(label, 20., 268., 11., DIM, 320.);
        line(20., 291., 320.);
        left(
            if s.detail {
                "▾  Token usage and unit prices"
            } else {
                "▸  Token usage and unit prices"
            },
            20.,
            314.,
            13.,
            WHITE,
            240.,
        );
        self.hit(rect(15., 292., 320., 43.), Action::Detail);
        line(20., 337., 320.);
        if prefs.source != Source::Demo {
            left("+  Add model", 20., 360., 13., WHITE, 210.);
            self.hit(rect(15., 340., 180., 40.), Action::Edit(None));
        } else {
            left("Select a model to edit rates", 20., 360., 12., DIM, 220.);
        }
        if s.pages() > 1 {
            self.pager(s, 294., 360., 80.)
        }
        if s.error.is_empty() && !models.is_empty() {
            let tokens = compact(total.tokens);
            left(
                &format!(
                    "{tokens} tokens   ·   {} day{}",
                    prefs.period.days(),
                    if prefs.period.days() == 1 { "" } else { "s" }
                ),
                20.,
                396.,
                11.,
                DIM,
                320.,
            );
        }
    }
}
