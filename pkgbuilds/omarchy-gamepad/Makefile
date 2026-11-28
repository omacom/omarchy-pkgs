CXX ?= g++
BASE_CXXFLAGS := -std=c++20 -O2 -Wall -Wextra -Werror -Wpedantic -fstack-protector-strong
ALL_CXXFLAGS := $(BASE_CXXFLAGS) $(CXXFLAGS)

.PHONY: all test test-sanitizers install clean

all: omarchy-gamepadd

omarchy-gamepadd: omarchy-gamepadd.cpp omarchy-gamepadd.hpp
	$(CXX) $(ALL_CXXFLAGS) -o $@ omarchy-gamepadd.cpp $(LDFLAGS)

test_gamepadd: test_gamepadd.cpp omarchy-gamepadd.cpp omarchy-gamepadd.hpp
	$(CXX) $(ALL_CXXFLAGS) -DOMARCHY_GAMEPADD_TESTING -o $@ test_gamepadd.cpp omarchy-gamepadd.cpp $(LDFLAGS)

test: test_gamepadd
	./test_gamepadd

test-sanitizers: test_gamepadd.cpp omarchy-gamepadd.cpp omarchy-gamepadd.hpp
	$(CXX) -std=c++20 -O1 -g -Wall -Wextra -Werror -Wpedantic -fsanitize=address,undefined -fno-omit-frame-pointer -DOMARCHY_GAMEPADD_TESTING -o test_gamepadd_san test_gamepadd.cpp omarchy-gamepadd.cpp
	./test_gamepadd_san
	rm -f test_gamepadd_san

install: omarchy-gamepadd
	install -Dm755 omarchy-gamepadd "$(DESTDIR)/usr/bin/omarchy-gamepadd"
	install -Dm644 omarchy-gamepad.service "$(DESTDIR)/usr/lib/systemd/user/omarchy-gamepad.service"
	install -Dm644 61-omarchy-steam-controller.rules "$(DESTDIR)/usr/lib/udev/rules.d/61-omarchy-steam-controller.rules"

clean:
	rm -f omarchy-gamepadd test_gamepadd test_gamepadd_san
