// Written by predict.py. Temperatures are above what U11 reads, after 20 minutes in still air.
#pragma once
struct Predicted { const char *state; float volts[3], amps[3], reference, amplifier, filter, rise[4]; };
static const Predicted PREDICTED[] = {
    {"Heaters off", {12.000f, 4.999f, 3.295f}, {0.008f, 0.017f, 0.034f}, 2.500f, 1.114f, 1.650f, {-1.5f, -1.3f, -0.9f, -0.8f}},
    {"Heater 1 on", {11.970f, 4.978f, 3.295f}, {0.145f, 0.312f, 0.035f}, 2.500f, 1.114f, 1.650f, {19.8f, 6.4f, 4.1f, -0.3f}},
    {"Heater 2 on", {11.970f, 4.978f, 3.295f}, {0.145f, 0.312f, 0.036f}, 2.500f, 1.114f, 1.650f, {4.6f, 15.6f, 2.4f, 1.7f}},
    {"Both heaters on", {11.950f, 4.958f, 3.294f}, {0.284f, 0.606f, 0.037f}, 2.500f, 1.114f, 1.650f, {24.6f, 22.2f, 7.2f, 2.0f}},
};
