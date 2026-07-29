# AI-Guided Synthetic FPGA Benchmark Generation Framework

An inverse-forward AI framework designed to generate synthetic FPGA benchmark circuits with controlled structural difficulty. This tool is specifically built to benchmark and stress-test alternative AI-based EDA tools, using Vivado strictly as a reference flow.

## Overview
Existing FPGA benchmarks provide realistic workloads but offer limited control over structural difficulty (fanout, logic depth, placement density). This framework uses XGBoost models to automatically generate valid, synthesizable Verilog circuits and constraint (XDC) files tailored to a user-specified congestion risk level (Levels 3, 4, 5, and 8). 

The generated artifacts are validated against Yosys (for structural integrity) and OpenROAD (for physical routing congestion). 

## Technologies Used
* **Languages:** Python, Verilog/RTL, XDC
* **AI/ML:** XGBoost, Scikit-learn
* **Graph Processing:** NetworkX
* **EDA Tools:** Yosys, OpenROAD, Vivado (Reference Flow)

## Prerequisites
* Python 3.9 - 3.12
* Required packages:
  ```bash
  pip install numpy pandas networkx scikit-learn xgboost joblib
