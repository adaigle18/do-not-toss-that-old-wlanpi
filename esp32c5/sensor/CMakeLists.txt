# ESP32-C5 sensor firmware for the recycled WLAN Pi: Wi-Fi scan (default) + pcap capture.
cmake_minimum_required(VERSION 3.22)

include($ENV{IDF_PATH}/tools/cmake/project.cmake)
idf_build_set_property(MINIMAL_BUILD ON)
project(esp32c5_sensor)
