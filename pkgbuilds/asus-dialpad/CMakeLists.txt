cmake_minimum_required(VERSION 3.20)
project(asus-dialpad VERSION 1.0.0 LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

add_library(asus_dialpad_core STATIC
  dial_engine.cpp
  hid_led.cpp
)
target_compile_options(asus_dialpad_core PRIVATE -Wall -Wextra -Wpedantic)

add_executable(asus-dialpad-daemon
  main.cpp
)
target_link_libraries(asus-dialpad-daemon PRIVATE asus_dialpad_core)
target_compile_options(asus-dialpad-daemon PRIVATE -Wall -Wextra -Wpedantic)

enable_testing()
add_executable(test_engine test_engine.cpp)
target_link_libraries(test_engine PRIVATE asus_dialpad_core)
target_compile_options(test_engine PRIVATE -Wall -Wextra -Wpedantic)
add_test(NAME dial_engine_tests COMMAND test_engine)

install(TARGETS asus-dialpad-daemon RUNTIME DESTINATION bin)
