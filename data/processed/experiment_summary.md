| Experiment / Policy | Mode / Verdict | Overlap % (`Case D`) | `max |t|` (`dudect`) | Held-Out Bal. Acc / Null 95% CI | $I_{\text{corr}}(X;Y)$ (bits) |
| --- | --- | :---: | :---: | :---: | :---: |
| **B2 Native Unisolated** | `unisolated` (`POSITIVE_CONTROL_CONFIRMED`) | — | `2307.6212` | `1.0000` / `[0.4559, 0.5439]` ($p=0.000999$) | `0.938381` (MM `0.021640`) |
| **B3 Native PR_SCHED_CORE** | `isolated` (`ISOLATION_VERIFIED`) | — | `1.4852` | `0.4708` / `[0.4628, 0.5391]` ($p=0.952048$) | `0.004188` (MM `0.017382`) |
| **B4 KVM Unisolated** | `unisolated` (`POSITIVE_CONTROL_CONFIRMED`) | 98.7409% (`50` Case D) | `168.4307` | `0.9960` / `[0.4600, 0.5440]` ($p=0.000999$) | `0.943018` (MM `0.021640`) |
| **B5 KVM H1 (--scope thread)** | `unisolated` (`POSITIVE_CONTROL_CONFIRMED`) | 98.7998% (`54` Case D) | `173.2130` | `0.9960` / `[0.4560, 0.5440]` ($p=0.000999$) | `0.935031` (MM `0.021640`) |
| **B6 KVM PR_SCHED_CORE** | `isolated` (`ISOLATION_VERIFIED`) | 0.0005% (`4952` Case D) | `1.4915` | `0.5137` / `[0.4615, 0.5377]` ($p=0.274725$) | `0.001652` (MM `0.021684`) |
| **B7 KVM 2-vCPU** | `isolated` (`ISOLATION_VERIFIED`) | 0.0008% (`4958` Case D) | `1.0710` | `0.4773` / `[0.4693, 0.5339]` ($p=0.930070$) | `0.000000` (MM `0.021815`) |
| **B8a KVM Same-L3** | `control` (`ISOLATION_VERIFIED`) | — | `2.1290` | `0.4837` / `[0.4557, 0.5438]` ($p=0.810190$) | `0.009024` (MM `0.021640`) |
| **B8b KVM Cross-CCX** | `control` (`ISOLATION_VERIFIED`) | — | `1.2107` | `0.4651` / `[0.4611, 0.5372]` ($p=0.975025$) | `0.011959` (MM `0.021640`) |
