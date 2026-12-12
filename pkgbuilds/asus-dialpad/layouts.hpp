#pragma once

#include <cstdint>
#include <string_view>

namespace asus_dialpad {

// All geometric parameters are in millimeters (mm), converted from ASUS's
// AsusDialPadFilter.inf (which stores them in 0.1 mm units).
struct DialLayout {
  const char* name;

  // Dial center and radii (mm from top-left of touchpad)
  double center_x_mm;
  double center_y_mm;
  double outer_radius_mm;
  double inner_radius_mm;
  double tolerance_radius_mm;

  // Rectangular capture region around dial center (mm offsets from center)
  double rect_top_mm;
  double rect_bottom_mm;
  double rect_left_mm;
  double rect_right_mm;

  // Top-right toggle switch zone (mm from top-left)
  // If switch_x_mm < 0, computed dynamically as (tp_width_mm - switch_w_mm).
  double switch_x_mm;
  double switch_y_mm;
  double switch_w_mm;
  double switch_h_mm;
  double switch_move_dist_mm;

  // Rotation threshold (arc length in mm per tick, ~20 deg at nominal radius)
  double rotate_dist_mm;
  double jitter_dist_mm;
  double step_degrees;

  bool in_dial_control_region(double x_mm, double y_mm) const {
    return x_mm >= (center_x_mm - rect_left_mm) &&
           x_mm <= (center_x_mm + rect_right_mm) &&
           y_mm >= (center_y_mm - rect_top_mm) &&
           y_mm <= (center_y_mm + rect_bottom_mm);
  }

  bool in_switch_zone(double x_mm, double y_mm, double tp_width_mm) const {
    double sx = switch_x_mm >= 0.0 ? switch_x_mm : (tp_width_mm - switch_w_mm);
    return x_mm >= sx && x_mm <= (sx + switch_w_mm + 2.0) &&
           y_mm >= switch_y_mm && y_mm <= (switch_y_mm + switch_h_mm);
  }
};

// Extracted from AsusDialPadFilter.inf (v24.0.0.21) & AsusDialPad.sys layout map
inline constexpr DialLayout kLayoutH75 = {
    .name = "H75",
    .center_x_mm = 17.3,
    .center_y_mm = 16.6,
    .outer_radius_mm = 15.0,
    .inner_radius_mm = 5.5,
    .tolerance_radius_mm = 17.7,
    .rect_top_mm = 25.0,
    .rect_bottom_mm = 20.0,
    .rect_left_mm = 25.0,
    .rect_right_mm = 20.0,
    .switch_x_mm = 114.2,
    .switch_y_mm = 0.0,
    .switch_w_mm = 10.0,
    .switch_h_mm = 12.0,
    .switch_move_dist_mm = 15.0,
    .rotate_dist_mm = 4.9,
    .jitter_dist_mm = 0.1,
    .step_degrees = 20.0,
};

inline constexpr DialLayout kLayoutH74 = {
    .name = "H74",
    .center_x_mm = 25.0,
    .center_y_mm = 24.7,
    .outer_radius_mm = 15.2,
    .inner_radius_mm = 5.5,
    .tolerance_radius_mm = 9.7,
    .rect_top_mm = 25.0,
    .rect_bottom_mm = 20.0,
    .rect_left_mm = 25.0,
    .rect_right_mm = 20.0,
    .switch_x_mm = 116.9,
    .switch_y_mm = 0.0,
    .switch_w_mm = 10.0,
    .switch_h_mm = 12.0,
    .switch_move_dist_mm = 15.0,
    .rotate_dist_mm = 4.9,
    .jitter_dist_mm = 0.1,
    .step_degrees = 20.0,
};

inline constexpr DialLayout kLayoutH82 = {
    .name = "H82",
    .center_x_mm = 16.6,
    .center_y_mm = 16.6,
    .outer_radius_mm = 15.0,
    .inner_radius_mm = 5.5,
    .tolerance_radius_mm = 17.7,
    .rect_top_mm = 26.0,
    .rect_bottom_mm = 20.0,
    .rect_left_mm = 25.0,
    .rect_right_mm = 20.0,
    .switch_x_mm = 117.8,
    .switch_y_mm = 0.0,
    .switch_w_mm = 10.0,
    .switch_h_mm = 12.0,
    .switch_move_dist_mm = 15.0,
    .rotate_dist_mm = 4.9,
    .jitter_dist_mm = 0.1,
    .step_degrees = 20.0,
};

inline constexpr DialLayout kLayoutH84 = {
    .name = "H84",
    .center_x_mm = 25.0,
    .center_y_mm = 24.7,
    .outer_radius_mm = 15.2,
    .inner_radius_mm = 5.5,
    .tolerance_radius_mm = 17.7,
    .rect_top_mm = 25.0,
    .rect_bottom_mm = 20.0,
    .rect_left_mm = 25.0,
    .rect_right_mm = 20.0,
    .switch_x_mm = 116.9,
    .switch_y_mm = 0.0,
    .switch_w_mm = 10.0,
    .switch_h_mm = 12.0,
    .switch_move_dist_mm = 15.0,
    .rotate_dist_mm = 4.9,
    .jitter_dist_mm = 0.1,
    .step_degrees = 20.0,
};

inline constexpr DialLayout kLayoutH85 = {
    .name = "H85",
    .center_x_mm = 17.0,
    .center_y_mm = 16.6,
    .outer_radius_mm = 15.0,
    .inner_radius_mm = 5.5,
    .tolerance_radius_mm = 17.7,
    .rect_top_mm = 23.6,
    .rect_bottom_mm = 20.0,
    .rect_left_mm = 22.2,
    .rect_right_mm = 20.0,
    .switch_x_mm = 116.9,
    .switch_y_mm = 0.0,
    .switch_w_mm = 10.0,
    .switch_h_mm = 12.0,
    .switch_move_dist_mm = 15.0,
    .rotate_dist_mm = 4.9,
    .jitter_dist_mm = 0.1,
    .step_degrees = 20.0,
};

inline constexpr DialLayout kLayoutH87 = {
    .name = "H87",
    .center_x_mm = 24.9,
    .center_y_mm = 22.0,
    .outer_radius_mm = 15.0,
    .inner_radius_mm = 5.5,
    .tolerance_radius_mm = 17.7,
    .rect_top_mm = 26.0,
    .rect_bottom_mm = 20.0,
    .rect_left_mm = 25.0,
    .rect_right_mm = 20.0,
    .switch_x_mm = 137.2,
    .switch_y_mm = 0.0,
    .switch_w_mm = 10.0,
    .switch_h_mm = 12.0,
    .switch_move_dist_mm = 15.0,
    .rotate_dist_mm = 4.9,
    .jitter_dist_mm = 0.1,
    .step_degrees = 20.0,
};

inline constexpr DialLayout kLayoutH96 = {
    .name = "H96",
    .center_x_mm = 17.3,
    .center_y_mm = 16.6,
    .outer_radius_mm = 15.0,
    .inner_radius_mm = 5.5,
    .tolerance_radius_mm = 17.7,
    .rect_top_mm = 23.6,
    .rect_bottom_mm = 20.0,
    .rect_left_mm = 22.2,
    .rect_right_mm = 20.0,
    .switch_x_mm = 137.5,
    .switch_y_mm = 0.0,
    .switch_w_mm = 10.0,
    .switch_h_mm = 12.0,
    .switch_move_dist_mm = 15.0,
    .rotate_dist_mm = 4.9,
    .jitter_dist_mm = 0.1,
    .step_degrees = 20.0,
};

struct DeviceMatch {
  const char* acpi_prefix;
  uint16_t vendor;
  uint16_t product;
  const DialLayout* layout;
};

// Device-to-layout table mirroring AsusDialPad.sys (0x1400261d0)
inline constexpr DeviceMatch kSupportedDevices[] = {
    {"ASCP1A03", 0x093A, 0x3034, &kLayoutH75},  // ProArt PX13 HN7306EA
    {"ASCF1A03", 0x0000, 0x0000, &kLayoutH75},
    {"ASCP1A00", 0x0000, 0x0000, &kLayoutH75},
    {"ASCF1A00", 0x0000, 0x0000, &kLayoutH75},
    {"ASCE1A00", 0x0000, 0x0000, &kLayoutH75},
    {"ASCP1A01", 0x0000, 0x0000, &kLayoutH96},
    {"ASCF1A01", 0x0000, 0x0000, &kLayoutH96},
    {"ASCP1A02", 0x0000, 0x0000, &kLayoutH96},
    {"ASCF1A02", 0x0000, 0x0000, &kLayoutH96},
    {"ASUE1A00", 0x0000, 0x0000, &kLayoutH74},
    {"ASUE1A01", 0x0000, 0x0000, &kLayoutH84},
    {"ASUE1A03", 0x0000, 0x0000, &kLayoutH82},
    {"ASUE1A04", 0x0000, 0x0000, &kLayoutH82},
    {"ASUP1A04", 0x0000, 0x0000, &kLayoutH82},
    {"ASUE1A05", 0x0000, 0x0000, &kLayoutH87},
    {"ASUP1A05", 0x0000, 0x0000, &kLayoutH87},
    {"",         0x093A, 0x3F02, &kLayoutH96},  // ProArt P16 Force
    {"",         0x093A, 0x4F01, &kLayoutH96},  // ProArt P16 Force
    {"",         0x04F3, 0x044A, &kLayoutH96},  // ProArt P16 Force
    {"",         0x04F3, 0x333F, &kLayoutH85},  // ProArt P14 Force
    {"",         0x093A, 0x4F02, &kLayoutH85},  // ProArt P14 Force
};

inline const DialLayout* match_device_layout(std::string_view hid_name,
                                             uint16_t vendor,
                                             uint16_t product) {
  for (const auto& entry : kSupportedDevices) {
    if (entry.vendor != 0 && entry.product != 0 &&
        entry.vendor == vendor && entry.product == product) {
      return entry.layout;
    }
    if (entry.acpi_prefix[0] != '\0' &&
        hid_name.find(entry.acpi_prefix) != std::string_view::npos) {
      return entry.layout;
    }
  }
  return nullptr;
}

}  // namespace asus_dialpad
